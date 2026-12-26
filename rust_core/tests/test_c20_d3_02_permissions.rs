//! C20-D3-02: replacing a file during `tg run --rewrite` apply keeps its permissions.

use std::fs;
use std::path::Path;
use std::process::{Command, Output};
use tempfile::tempdir;

/// `--json` selects plan-then-apply; without it this is the one-shot in-place fast path.
fn apply(file: &Path, json: bool) -> Output {
    let mut command = Command::new(env!("CARGO_BIN_EXE_tg"));
    command.args(["run", "--lang", "python", "--rewrite", "bar($A)", "--apply"]);
    if json {
        command.arg("--json");
    }
    command.arg("foo($A)").arg(file);
    command.output().expect("tg run must execute")
}

fn assert_applied(file: &Path, json: bool) {
    let output = apply(file, json);
    assert!(
        output.status.success(),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(fs::read_to_string(file).unwrap(), "bar(1)\n");
}

#[cfg(windows)]
fn grant_everyone_read(file: &Path) {
    let status = Command::new("icacls")
        .arg(file)
        .args(["/grant", "*S-1-1-0:(R)"])
        .output()
        .expect("icacls must execute")
        .status;
    assert!(status.success(), "icacls grant failed");
}

#[cfg(windows)]
fn has_everyone_allow_ace(file: &Path) -> bool {
    let output = Command::new("powershell")
        .args(["-NoProfile", "-Command"])
        .arg("(Get-Acl -LiteralPath $env:TG_TEST_ACL_PATH).Sddl")
        .env("TG_TEST_ACL_PATH", file)
        // A PowerShell 7 parent's module path stops Windows PowerShell loading Get-Acl.
        .env_remove("PSModulePath")
        .output()
        .expect("powershell must execute");
    let sddl = String::from_utf8_lossy(&output.stdout).into_owned();
    assert!(
        output.status.success() && sddl.contains("D:"),
        "could not read SDDL: {sddl} {}",
        String::from_utf8_lossy(&output.stderr)
    );
    sddl.split('(')
        .any(|ace| ace.starts_with("A;") && ace.trim_end().ends_with(";;;WD)"))
}

#[cfg(windows)]
fn assert_keeps_explicit_acl(json: bool) {
    let dir = tempdir().unwrap();
    let file = dir.path().join("a.py");
    fs::write(&file, "foo(1)\n").unwrap();
    assert!(!has_everyone_allow_ace(&file), "fixture already grants WD");
    grant_everyone_read(&file);
    assert!(has_everyone_allow_ace(&file), "fixture grant did not apply");

    assert_applied(&file, json);

    assert!(
        has_everyone_allow_ace(&file),
        "explicit Everyone allow entry was dropped by the apply (json={json})"
    );
}

#[cfg(windows)]
#[test]
fn d3_02_apply_json_keeps_explicit_acl_windows() {
    assert_keeps_explicit_acl(true);
}

#[cfg(windows)]
#[test]
fn d3_02_bare_apply_keeps_explicit_acl_windows() {
    assert_keeps_explicit_acl(false);
}

/// A refused replacement must not strand a temp copy of the new bytes beside the target.
/// `switches` are the `attrib` arguments that make the target read-only.
#[cfg(windows)]
fn assert_refusal_leaves_no_temp(switches: &[&str], expected_attributes: u32) {
    use std::os::windows::fs::MetadataExt;
    let dir = tempdir().unwrap();
    let file = dir.path().join("a.py");
    fs::write(&file, "foo(1)\n").unwrap();
    let status = Command::new("attrib")
        .args(switches)
        .arg(&file)
        .status()
        .expect("attrib must execute");
    assert!(status.success(), "attrib failed");
    // Read-only, hidden, system, archive and not-indexed: the bits that decide what clearing
    // read-only leaves behind. Compression and the like are inherited from the temp folder.
    let attributes = fs::metadata(&file).unwrap().file_attributes() & 0x2027;
    assert_eq!(attributes, expected_attributes);

    let output = apply(&file, true);

    assert!(!output.status.success(), "read-only target must be refused");
    assert_eq!(fs::read_to_string(&file).unwrap(), "foo(1)\n");
    let names: Vec<_> = fs::read_dir(dir.path())
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(names, ["a.py"], "refused apply left files behind");
}

#[cfg(windows)]
#[test]
fn d3_02_apply_json_refused_on_readonly_leaves_no_temp_windows() {
    // FILE_ATTRIBUTE_READONLY | FILE_ATTRIBUTE_ARCHIVE
    assert_refusal_leaves_no_temp(&["-I", "+R"], 0x21);
}

#[cfg(windows)]
#[test]
fn d3_02_apply_json_refused_on_readonly_only_leaves_no_temp_windows() {
    // Read-only and nothing else: clearing it must not produce the "unchanged" value 0.
    assert_refusal_leaves_no_temp(&["-A", "-I", "+R"], 0x1);
}

/// KNOWN LIMITATION, finding C20-D3-F3: inherited entries are recomputed from the current parent,
/// so a file moved between folders gains the destination's inherited access on plan-then-apply.
/// Both apply forms must still succeed on such a file.
#[cfg(windows)]
#[test]
fn d3_02_moved_file_applies_and_bare_apply_keeps_its_acl_windows() {
    for json in [false, true] {
        let dir = tempdir().unwrap();
        let private = dir.path().join("private");
        let shared = dir.path().join("shared");
        fs::create_dir(&private).unwrap();
        fs::create_dir(&shared).unwrap();
        let status = Command::new("icacls")
            .arg(&shared)
            .args(["/grant", "*S-1-1-0:(OI)(CI)(R)"])
            .output()
            .expect("icacls must execute")
            .status;
        assert!(status.success(), "icacls grant failed");
        let file = shared.join("a.py");
        fs::write(private.join("a.py"), "foo(1)\n").unwrap();
        // A same-volume move keeps the security descriptor the file already has.
        fs::rename(private.join("a.py"), &file).unwrap();
        assert!(
            !has_everyone_allow_ace(&file),
            "moved file already grants WD"
        );

        assert_applied(&file, json);

        // The bare apply writes in place, so it can never gain the folder's access. Whether the
        // plan-then-apply replacement gains it depends on the host (the GitHub Windows runner does
        // not), so that outcome is documented in CONTRACTS.md and not asserted here.
        if !json {
            assert!(!has_everyone_allow_ace(&file), "bare apply changed the ACL");
        }
    }
}

#[cfg(unix)]
fn assert_keeps_mode(json: bool, modes: &[u32]) {
    use std::os::unix::fs::PermissionsExt;
    for &mode in modes {
        let dir = tempdir().unwrap();
        let file = dir.path().join("a.py");
        fs::write(&file, "foo(1)\n").unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(mode)).unwrap();
        let bits = || fs::metadata(&file).unwrap().permissions().mode() & 0o7777;
        assert_eq!(bits(), mode, "fixture mode did not apply");

        assert_applied(&file, json);

        let actual = bits();
        assert_eq!(
            actual, mode,
            "mode {mode:o} became {actual:o} (json={json})"
        );
    }
}

/// Same user and group, so setuid and setgid must survive the replacement.
#[cfg(unix)]
#[test]
fn d3_02_apply_json_keeps_mode_unix() {
    assert_keeps_mode(true, &[0o755, 0o600, 0o4755, 0o2755]);
}

#[cfg(unix)]
#[test]
fn d3_02_bare_apply_keeps_mode_unix() {
    // An in-place write makes the kernel clear setuid/setgid, so only plain modes here.
    assert_keeps_mode(false, &[0o755, 0o600]);
}
