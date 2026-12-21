use std::fs;
use std::path::Path;
use std::process::Command;

use serde_json::Value;
use tempfile::tempdir;

fn run_apply_with_manifest(cwd: &Path, manifest_arg: &str) -> std::process::Output {
    Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(cwd)
        .args([
            "run",
            "--lang",
            "python",
            "--pattern",
            "def $F($$$ARGS): return $EXPR",
            "--rewrite",
            "lambda $$$ARGS: $EXPR",
            "--apply",
            "--json",
            "--audit-manifest",
            manifest_arg,
            "sample file.py",
        ])
        .output()
        .unwrap()
}

fn write_sample(cwd: &Path) {
    fs::write(cwd.join("sample file.py"), "def add(x, y): return x + y\n").unwrap();
}

#[test]
fn apply_audit_manifest_accepts_relative_and_absolute_paths() {
    let cases = [
        ("audit.json", "audit.json", false),
        ("./dotted.json", "dotted.json", false),
        ("missing/audit.json", "missing/audit.json", false),
        ("out/file.json", "out/file.json", true),
    ];

    for (manifest_arg, expected_rel, precreate_out) in cases {
        let dir = tempdir().unwrap();
        write_sample(dir.path());
        if precreate_out {
            fs::create_dir(dir.path().join("out")).unwrap();
        }

        let output = run_apply_with_manifest(dir.path(), manifest_arg);
        assert!(
            output.status.success(),
            "case {manifest_arg} failed: stdout={}\nstderr={}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );

        let manifest_path = dir.path().join(expected_rel);
        let parsed: Value = serde_json::from_slice(&fs::read(&manifest_path).unwrap())
            .unwrap_or_else(|err| panic!("case {manifest_arg}: invalid manifest JSON: {err}"));
        assert_eq!(parsed["kind"], "rewrite-audit-manifest");
        assert_eq!(
            fs::read_to_string(dir.path().join("sample file.py")).unwrap(),
            "lambda x, y: x + y\n"
        );
    }

    // Absolute path in the current directory.
    let dir = tempdir().unwrap();
    write_sample(dir.path());
    let abs_manifest = dir.path().join("abs-audit.json");
    let output = run_apply_with_manifest(dir.path(), &abs_manifest.to_string_lossy());
    assert!(
        output.status.success(),
        "absolute case failed: stdout={}\nstderr={}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    let parsed: Value = serde_json::from_slice(&fs::read(&abs_manifest).unwrap()).unwrap();
    assert_eq!(parsed["kind"], "rewrite-audit-manifest");
}

#[test]
fn apply_verify_bare_filename_runs_validation_hooks_with_and_without_manifest() {
    #[cfg(windows)]
    let hook_cmd = "cmd.exe /d /c echo validated";
    #[cfg(not(windows))]
    let hook_cmd = "sh -c 'echo validated'";

    for (hook_flag, manifest_arg) in [
        ("--lint-cmd", None),
        ("--test-cmd", None),
        ("--lint-cmd", Some("audit.json")),
        ("--test-cmd", Some("out/audit.json")),
    ] {
        let dir = tempdir().unwrap();
        let file = dir.path().join("x.py");
        fs::write(&file, "foo(3)\n").unwrap();

        let mut cmd = Command::new(env!("CARGO_BIN_EXE_tg"));
        cmd.current_dir(dir.path()).args([
            "run",
            "--lang",
            "python",
            "--pattern",
            "foo($A)",
            "--rewrite",
            "bar($A)",
            "--apply",
            "--verify",
            hook_flag,
            hook_cmd,
            "--json",
        ]);
        if let Some(manifest) = manifest_arg {
            cmd.args(["--audit-manifest", manifest]);
        }
        cmd.arg("x.py");

        let output = cmd.output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            output.status.success(),
            "hook={hook_flag} manifest={manifest_arg:?} failed: stdout={stdout}\nstderr={stderr}"
        );
        let parsed: Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(parsed["validation"]["success"], true, "payload={parsed}");
        assert_eq!(fs::read_to_string(&file).unwrap(), "bar(3)\n");
        if let Some(manifest) = manifest_arg {
            let manifest_json: Value =
                serde_json::from_slice(&fs::read(dir.path().join(manifest)).unwrap()).unwrap();
            assert_eq!(manifest_json["kind"], "rewrite-audit-manifest");
        }
    }
}

#[cfg(windows)]
#[test]
fn apply_audit_manifest_refuses_relative_path_through_junction_windows() {
    let dir = tempdir().unwrap();
    let outside = tempdir().unwrap();
    write_sample(dir.path());

    let junction_dir = dir.path().join("linked");
    let created = Command::new("cmd")
        .args(["/c", "mklink", "/J"])
        .arg(&junction_dir)
        .arg(outside.path())
        .output()
        .is_ok_and(|output| output.status.success());
    assert!(created, "failed to create test junction via mklink /J");

    let output = run_apply_with_manifest(dir.path(), "linked/audit.json");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !output.status.success(),
        "apply must refuse relative audit manifest through a junction; stdout={}\nstderr={stderr}",
        String::from_utf8_lossy(&output.stdout),
    );
    assert!(
        stderr.contains("audit manifest parent refused by anchored directory open"),
        "expected anchored directory refusal context in stderr, got: {stderr}"
    );
    assert!(
        !outside.path().join("audit.json").exists(),
        "audit manifest must not be created through the junction"
    );
    assert_eq!(
        fs::read_to_string(dir.path().join("sample file.py")).unwrap(),
        "def add(x, y): return x + y\n",
        "source file must remain untouched when manifest preparation refuses a junction"
    );
}

#[cfg(unix)]
#[test]
fn apply_audit_manifest_refuses_relative_path_through_symlink_unix() {
    use std::os::unix::fs::symlink;

    let dir = tempdir().unwrap();
    let outside = tempdir().unwrap();
    write_sample(dir.path());

    let linked_dir = dir.path().join("linked");
    symlink(outside.path(), &linked_dir).unwrap();

    let output = run_apply_with_manifest(dir.path(), "linked/audit.json");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !output.status.success(),
        "apply must refuse relative audit manifest through a symlink directory; stdout={}\nstderr={stderr}",
        String::from_utf8_lossy(&output.stdout),
    );
    assert!(
        stderr.contains("audit manifest parent refused by anchored directory open"),
        "expected anchored directory refusal context in stderr, got: {stderr}"
    );
    assert!(
        !outside.path().join("audit.json").exists(),
        "audit manifest must not be created through the symlink"
    );
    assert_eq!(
        fs::read_to_string(dir.path().join("sample file.py")).unwrap(),
        "def add(x, y): return x + y\n",
        "source file must remain untouched when manifest preparation refuses a symlink"
    );
}
