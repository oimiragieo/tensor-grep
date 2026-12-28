//! `tg run --apply --json` rewrites files whose path is longer than MAX_PATH.

#![cfg(windows)]

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use tempfile::{tempdir, TempDir};

/// A file more than 260 characters deep. `std` creates it through its own long-path handling.
fn deep_file() -> (TempDir, PathBuf) {
    let root = tempdir().unwrap();
    let mut dir = root.path().to_path_buf();
    while dir.as_os_str().len() < 300 {
        dir.push("d".repeat(40));
    }
    fs::create_dir_all(&dir).unwrap();
    let file = dir.join("a.py");
    fs::write(&file, "foo(1)\n").unwrap();
    (root, file)
}

/// `file` through this machine's administrative share. Where it cannot be reached: skipped on a
/// developer's machine, a failure in CI.
fn share_of(file: &Path) -> Option<String> {
    let (drive, rest) = file.to_str()?.split_once(':')?;
    let shared = format!(r"\\localhost\{drive}${rest}");
    if fs::metadata(&shared).is_ok() {
        return Some(shared);
    }
    assert!(
        std::env::var_os("CI").is_none(),
        "the administrative share is required in CI"
    );
    eprintln!("SKIPPED share case: the administrative share is not reachable");
    None
}

/// Runs the rewrite on `spelled`, a path naming `file`, from `cwd`.
fn assert_apply(cwd: &Path, spelled: &str, file: &Path, json: bool) {
    let mut command = Command::new(env!("CARGO_BIN_EXE_tg"));
    command.args(["run", "--lang", "python", "--rewrite", "bar($A)", "--apply"]);
    if json {
        command.arg("--json");
    }
    let output = command
        .arg("foo($A)")
        .arg(spelled)
        .current_dir(cwd)
        .output()
        .expect("tg run must execute");
    assert!(
        output.status.success(),
        "spelled={spelled}\nstdout={}\nstderr={}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        fs::read_to_string(file).unwrap(),
        "bar(1)\n",
        "spelled={spelled}"
    );
    let left: Vec<_> = fs::read_dir(file.parent().unwrap())
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(left, ["a.py"], "spelled={spelled}");
}

#[test]
fn c21_bare_apply_on_a_long_path_control() {
    let (root, file) = deep_file();
    assert_apply(root.path(), file.to_str().unwrap(), &file, false);
}

#[test]
fn c21_apply_json_on_a_long_absolute_path() {
    let (root, file) = deep_file();
    assert_apply(root.path(), file.to_str().unwrap(), &file, true);
}

#[test]
fn c21_apply_json_on_a_long_relative_path_with_dotdot_and_slashes() {
    let (root, file) = deep_file();
    fs::create_dir(root.path().join("x")).unwrap();
    let relative = file.strip_prefix(root.path()).unwrap();
    let spelled = format!("x/../{}", relative.to_str().unwrap().replace('\\', "/"));
    assert_apply(root.path(), &spelled, &file, true);
}

#[test]
fn c21_apply_json_on_an_already_prefixed_path() {
    let (root, file) = deep_file();
    let spelled = format!(r"\\?\{}", file.display());
    assert_apply(root.path(), &spelled, &file, true);
}

#[test]
fn c21_apply_json_on_a_long_share_path() {
    let (root, file) = deep_file();
    let Some(spelled) = share_of(&file) else {
        return;
    };
    assert_apply(root.path(), &spelled, &file, true);
}

/// Control for the long share case: the same rewrite on a share path well under MAX_PATH.
#[test]
fn c21_apply_json_on_a_short_share_path() {
    let root = tempdir().unwrap();
    let file = root.path().join("a.py");
    fs::write(&file, "foo(1)\n").unwrap();
    assert!(file.to_str().unwrap().len() < 200, "{file:?}");
    let Some(spelled) = share_of(&file) else {
        return;
    };
    assert_apply(root.path(), &spelled, &file, true);
}

/// A share has no POSIX rename, so a file someone holds open cannot be replaced.
#[test]
fn c21_apply_on_a_share_leaves_a_file_a_reader_holds_open() {
    let root = tempdir().unwrap();
    let file = root.path().join("a.py");
    fs::write(&file, "foo(1)\n").unwrap();
    let Some(spelled) = share_of(&file) else {
        return;
    };
    let reader = fs::File::open(&file).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--lang",
            "python",
            "--rewrite",
            "bar($A)",
            "--apply",
            "--json",
        ])
        .arg("foo($A)")
        .arg(&spelled)
        .output()
        .expect("tg run must execute");
    drop(reader);
    assert!(!output.status.success(), "{output:?}");
    assert_eq!(fs::read_to_string(&file).unwrap(), "foo(1)\n");
    let left: Vec<_> = fs::read_dir(root.path())
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(left, ["a.py"], "{output:?}");
}
