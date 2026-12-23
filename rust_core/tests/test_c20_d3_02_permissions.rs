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
#[cfg(windows)]
#[test]
fn d3_02_apply_json_refused_on_readonly_leaves_no_temp_windows() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("a.py");
    fs::write(&file, "foo(1)\n").unwrap();
    let mut permissions = fs::metadata(&file).unwrap().permissions();
    permissions.set_readonly(true);
    fs::set_permissions(&file, permissions).unwrap();

    let output = apply(&file, true);

    assert!(!output.status.success(), "read-only target must be refused");
    assert_eq!(fs::read_to_string(&file).unwrap(), "foo(1)\n");
    let names: Vec<_> = fs::read_dir(dir.path())
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(names, ["a.py"], "refused apply left files behind");
}

#[cfg(unix)]
fn assert_keeps_mode(json: bool) {
    use std::os::unix::fs::PermissionsExt;
    for mode in [0o755, 0o600] {
        let dir = tempdir().unwrap();
        let file = dir.path().join("a.py");
        fs::write(&file, "foo(1)\n").unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(mode)).unwrap();

        assert_applied(&file, json);

        let actual = fs::metadata(&file).unwrap().permissions().mode() & 0o777;
        assert_eq!(
            actual, mode,
            "mode {mode:o} became {actual:o} (json={json})"
        );
    }
}

#[cfg(unix)]
#[test]
fn d3_02_apply_json_keeps_mode_unix() {
    assert_keeps_mode(true);
}

#[cfg(unix)]
#[test]
fn d3_02_bare_apply_keeps_mode_unix() {
    assert_keeps_mode(false);
}
