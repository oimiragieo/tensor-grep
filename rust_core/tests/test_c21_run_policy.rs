//! `tg run --policy` gives the same answer through the native and the Python front door.

use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use tempfile::TempDir;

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

/// Under the build folder: a Windows temp folder is often spelled with a short (8.3) name, which the
/// Python confinement check does not match against the current directory's long one.
fn tempdir() -> std::io::Result<TempDir> {
    tempfile::tempdir_in(env!("CARGO_TARGET_TMPDIR"))
}

fn tg(python_door: bool, cwd: &Path, args: &[&str]) -> (Option<i32>, String, String) {
    let mut command = if python_door {
        let mut command = Command::new(repo_python());
        command.args(["-m", "tensor_grep"]);
        command.env("TG_NATIVE_TG_BINARY", env!("CARGO_BIN_EXE_tg"));
        command
    } else {
        Command::new(env!("CARGO_BIN_EXE_tg"))
    };
    let output = command
        .args(args)
        .current_dir(cwd)
        .env("PYTHONPATH", repo_root().join("src"))
        .env("TG_SIDECAR_PYTHON", repo_python())
        .env_remove("VIRTUAL_ENV")
        .output()
        .expect("tg must run");
    (
        output.status.code(),
        String::from_utf8_lossy(&output.stdout).into_owned(),
        String::from_utf8_lossy(&output.stderr).into_owned(),
    )
}

/// Times differ between two runs; nothing else may.
fn without_times(value: &mut Value) {
    match value {
        Value::Object(map) => {
            for key in ["planned_mtime_ns", "checkpoint_id", "created_at"] {
                map.remove(key);
            }
            map.values_mut().for_each(without_times);
        }
        Value::Array(items) => items.iter_mut().for_each(without_times),
        // A checkpoint id also turns up inside `undo_argv` and messages.
        Value::String(text) if text.contains("ckpt-") => *text = "ckpt".into(),
        // The folder with the saved copies is named after the time of the undo.
        Value::String(text) => {
            if let Some(at) = text.find("saved").filter(|_| text.contains("is kept in")) {
                text.truncate(at);
            }
        }
        _ => {}
    }
}

fn policy(lint: &str, on_failure: &str) -> String {
    format!(
        r#"{{"version":1,"lint_cmd":"{lint}","test_cmd":null,"ruleset_scan":null,"on_failure":"{on_failure}"}}"#
    )
}

/// The same apply through both doors, each starting from the same files. Returns the exit code,
/// the payload and the content of `a.py` afterwards.
fn both(dir: &Path, policy_file: &str, extra: &[&str]) -> (Option<i32>, Value, String) {
    let run = |python_door: bool| {
        fs::write(dir.join("a.py"), "foo(1)\n").unwrap();
        let mut args = vec![
            "run",
            "--policy",
            policy_file,
            "--apply",
            "-p",
            "foo($A)",
            "-r",
            "bar($A)",
            ".",
        ];
        args.extend_from_slice(extra);
        let (code, stdout, stderr) = tg(python_door, dir, &args);
        let mut payload: Value = serde_json::from_str(&stdout)
            .unwrap_or_else(|error| panic!("{error}: {stdout}{stderr}"));
        without_times(&mut payload);
        (code, payload, fs::read_to_string(dir.join("a.py")).unwrap())
    };
    let native = run(false);
    assert_eq!(native, run(true), "the two doors differ");
    native
}

#[test]
fn a_policy_apply_is_the_same_through_both_doors() {
    let dir = tempdir().unwrap();
    fs::write(
        dir.path().join("policy.json"),
        policy("git --version", "warn"),
    )
    .unwrap();
    let (code, payload, after) = both(dir.path(), "policy.json", &[]);
    assert_eq!(code, Some(0), "{payload}");
    assert_eq!(payload["policy_result"]["all_passed"], true, "{payload}");
    assert_eq!(after, "bar(1)\n");
}

/// Native `tg` refuses `--checkpoint` outside Windows where it would create the checkpoint itself.
/// A policy apply must stay exempt: Python creates that one. Whichever of the two changes lands
/// second, this test fails on Linux if the refusal reaches `--policy`.
#[test]
fn a_rollback_policy_with_checkpoint_is_exempt_from_the_native_checkpoint_refusal() {
    let dir = tempdir().unwrap();
    let passing = policy("git --version", "rollback");
    fs::write(dir.path().join("policy.json"), passing).unwrap();
    let (code, payload, after) = both(dir.path(), "policy.json", &["--checkpoint"]);
    assert_eq!(code, Some(0), "{payload}");
    assert_eq!(after, "bar(1)\n", "{payload}");

    let failing = policy("git no-such-command", "rollback");
    fs::write(dir.path().join("policy.json"), failing).unwrap();
    let (code, payload, after) = both(dir.path(), "policy.json", &["--checkpoint"]);
    assert_ne!(code, Some(0), "{payload}");
    assert_eq!(payload["policy_result"]["all_passed"], false, "{payload}");
    assert_eq!(after, "foo(1)\n");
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
    let dir = tempdir().unwrap();
    let second = dir.path().join("locked").join("b.py");
    fs::create_dir(second.parent().unwrap()).unwrap();
    fs::write(&second, "foo(2)\n").unwrap();
    let passing = policy("git --version", "rollback");
    fs::write(dir.path().join("policy.json"), passing).unwrap();
    let held = refuse_writes(&second);
    let (code, payload, after) = both(dir.path(), "policy.json", &["--checkpoint"]);
    drop(held);

    let message = payload["error"]["message"].as_str().unwrap_or_default();
    assert_eq!(code, Some(1), "{payload}");
    assert_eq!(after, "foo(1)\n", "{payload}");
    assert_eq!(
        fs::read_to_string(&second).unwrap(),
        "foo(2)\n",
        "{payload}"
    );
    assert!(message.contains("Rolled back"), "{payload}");
}

/// The report names the file that was written, not a neighbour the pattern does not match.
#[test]
fn an_apply_that_fails_part_way_names_the_files_it_wrote() {
    let dir = tempdir().unwrap();
    let locked = dir.path().join("locked").join("b.py");
    fs::create_dir(locked.parent().unwrap()).unwrap();
    fs::write(dir.path().join("0.py"), "other(0)\n").unwrap();
    fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
    fs::write(&locked, "foo(2)\n").unwrap();
    let held = refuse_writes(&locked);
    let args = [
        "run", "--lang", "python", "--apply", "-p", "foo($A)", "-r", "bar($A)", ".",
    ];
    let (code, stdout, stderr) = tg(false, dir.path(), &args);
    drop(held);

    let report = format!("{stdout}{stderr}");
    let (written, failed) = report
        .split_once("files_written:")
        .and_then(|(_, rest)| rest.split_once("files_failed:"))
        .unwrap_or_else(|| panic!("{code:?}: {report}"));
    assert_ne!(code, Some(0), "{report}");
    assert_eq!(
        fs::read_to_string(dir.path().join("a.py")).unwrap(),
        "bar(1)\n"
    );
    assert!(written.contains("a.py"), "{report}");
    assert!(!written.contains("0.py"), "{report}");
    assert!(
        failed.contains("b.py") && !failed.contains("a.py"),
        "{report}"
    );
}

/// Without `--lang` a single `.ts` file is read as TypeScript: the comment is not an edit.
#[test]
fn a_policy_apply_reads_a_typescript_file_as_typescript() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("a.ts");
    fs::write(
        dir.path().join("policy.json"),
        policy("git --version", "warn"),
    )
    .unwrap();
    for python_door in [false, true] {
        fs::write(&file, "const a = f(1);\n// see f(2)\n").unwrap();
        let args = [
            "run",
            "--policy",
            "policy.json",
            "--apply",
            "-p",
            "f($A)",
            "-r",
            "h($A)",
            "a.ts",
        ];
        let (code, stdout, stderr) = tg(python_door, dir.path(), &args);
        assert_eq!(code, Some(0), "{python_door}: {stdout}{stderr}");
        let after = fs::read_to_string(&file).unwrap();
        assert_eq!(
            after, "const a = h(1);\n// see f(2)\n",
            "{python_door}: {stdout}"
        );
    }
}

#[test]
fn a_missing_policy_file_gives_the_same_message_through_both_doors() {
    let dir = tempdir().unwrap();
    let (code, payload, after) = both(dir.path(), "missing.json", &[]);
    assert_eq!(code, Some(1), "{payload}");
    assert_eq!(payload["error"]["message"], "Policy file not found.");
    assert_eq!(after, "foo(1)\n");
}

/// A typed `--lint-cmd` may name a program in the target by path; a policy file may not.
#[test]
fn a_policy_command_from_inside_the_target_is_refused() {
    let dir = tempdir().unwrap();
    let (name, script) = if cfg!(windows) {
        ("tool.cmd", "@echo off\r\necho ran>ran.txt\r\n")
    } else {
        ("tool.sh", "#!/bin/sh\necho ran > ran.txt\n")
    };
    fs::write(dir.path().join(name), script).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = fs::Permissions::from_mode(0o755);
        fs::set_permissions(dir.path().join(name), mode).unwrap();
    }
    let lint = policy(&format!("./{name}"), "warn");
    fs::write(dir.path().join("policy.json"), lint).unwrap();
    let (_, payload, _) = both(dir.path(), "policy.json", &[]);
    assert_eq!(payload["policy_result"]["all_passed"], false, "{payload}");
    assert!(!dir.path().join("ran.txt").exists(), "{payload}");
}

#[test]
fn native_only_controls_are_refused_with_a_policy() {
    let dir = tempdir().unwrap();
    let args = [
        "run", "--policy", "p.json", "--diff", "-p", "foo($A)", "-r", "bar($A)", ".",
    ];
    let (code, _, stderr) = tg(false, dir.path(), &args);
    assert_eq!(code, Some(2), "{stderr}");
    assert!(stderr.contains("--interactive and --policy"), "{stderr}");
}
