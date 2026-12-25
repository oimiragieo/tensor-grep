//! A rollback policy needs `--checkpoint`, and must work on every system through the Python door.

use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .to_path_buf()
}

fn repo_python() -> PathBuf {
    let windows = repo_root().join(".venv").join("Scripts").join("python.exe");
    if windows.exists() {
        return windows;
    }
    repo_root().join(".venv").join("bin").join("python")
}

/// `tg run --apply --policy --checkpoint` in `dir`, with a policy whose lint command is `lint`.
fn run(dir: &Path, lint: &str) -> (Option<i32>, Value) {
    let policy = format!(
        r#"{{"version":1,"lint_cmd":"{lint}","test_cmd":null,"ruleset_scan":null,"on_failure":"rollback"}}"#
    );
    fs::write(dir.join("policy.json"), policy).unwrap();
    let output = Command::new(repo_python())
        .args(["-m", "tensor_grep", "run", "--lang", "python", "--apply"])
        .args(["--policy", "policy.json", "--checkpoint"])
        .args(["-p", "foo($A)", "-r", "bar($A)", "."])
        .current_dir(dir)
        .env("PYTHONPATH", repo_root().join("src"))
        .env("TG_NATIVE_TG_BINARY", env!("CARGO_BIN_EXE_tg"))
        .env_remove("VIRTUAL_ENV")
        .output()
        .expect("python must run");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let payload = serde_json::from_str(&stdout).unwrap_or_else(|error| {
        panic!(
            "{error}: {stdout}{}",
            String::from_utf8_lossy(&output.stderr)
        )
    });
    (output.status.code(), payload)
}

fn apply(lint: &str) -> (Option<i32>, Value, String) {
    // Not the system temp folder: a short (8.3) spelling of it fails the confinement check.
    let dir = tempfile::tempdir_in(env!("CARGO_TARGET_TMPDIR")).unwrap();
    fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
    let (code, payload) = run(dir.path(), lint);
    let after = fs::read_to_string(dir.path().join("a.py")).unwrap();
    (code, payload, after)
}

#[test]
fn a_rollback_policy_with_checkpoint_applies() {
    let (code, payload, after) = apply("git --version");
    assert_eq!(code, Some(0), "{payload}");
    assert_eq!(payload["policy_result"]["all_passed"], true, "{payload}");
    assert_eq!(after, "bar(1)\n", "{payload}");
}

#[test]
fn a_rollback_policy_whose_check_fails_restores_the_file() {
    let (code, payload, after) = apply("git no-such-command");
    assert_ne!(code, Some(0), "{payload}");
    assert_eq!(payload["policy_result"]["all_passed"], false, "{payload}");
    assert_eq!(after, "foo(1)\n", "{payload}");
}

/// Makes the write of `file` fail while it stays readable, until the guard is dropped.
#[cfg(windows)]
fn refuse_writes(file: &Path) -> impl Drop {
    use std::os::windows::fs::OpenOptionsExt;
    const FILE_SHARE_READ: u32 = 1;
    struct Held(#[allow(dead_code)] fs::File);
    impl Drop for Held {
        fn drop(&mut self) {}
    }
    Held(
        fs::OpenOptions::new()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .open(file)
            .unwrap(),
    )
}

#[cfg(unix)]
fn refuse_writes(file: &Path) -> impl Drop {
    use std::os::unix::fs::PermissionsExt;
    fn set(path: &Path, mode: u32) {
        fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
    }
    struct Locked(PathBuf);
    impl Drop for Locked {
        fn drop(&mut self) {
            set(self.0.parent().unwrap(), 0o755);
            set(&self.0, 0o644);
        }
    }
    set(file, 0o444);
    set(file.parent().unwrap(), 0o555);
    Locked(file.to_path_buf())
}

#[test]
fn a_rollback_policy_restores_the_files_of_an_apply_that_fails_part_way() {
    let dir = tempfile::tempdir_in(env!("CARGO_TARGET_TMPDIR")).unwrap();
    let second = dir.path().join("locked").join("b.py");
    fs::create_dir(second.parent().unwrap()).unwrap();
    fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
    fs::write(&second, "foo(2)\n").unwrap();
    let held = refuse_writes(&second);
    let (code, payload) = run(dir.path(), "git --version");
    drop(held);

    let message = payload["error"]["message"].as_str().unwrap_or_default();
    assert_eq!(code, Some(1), "{payload}");
    assert_eq!(
        fs::read_to_string(dir.path().join("a.py")).unwrap(),
        "foo(1)\n",
        "{payload}"
    );
    assert_eq!(
        fs::read_to_string(&second).unwrap(),
        "foo(2)\n",
        "{payload}"
    );
    assert!(message.contains("Rolled back"), "{payload}");
}
