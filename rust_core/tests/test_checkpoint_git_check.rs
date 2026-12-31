//! Native checkpoints start git by the same rule as the Python commands.
#![cfg(windows)]

use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use tempfile::tempdir;

/// A stand-in program that records that it ran (when `TG_TEST_MARKER` is set) and fails.
const STUB: &str = r#"
fn main() {
    if let Some(marker) = std::env::var_os("TG_TEST_MARKER") {
        std::fs::write(marker, "ran").expect("write marker");
    }
    std::process::exit(1);
}
"#;

fn build_stub(directory: &Path, name: &str) -> PathBuf {
    let source = directory.join("stub.rs");
    let stub = directory.join(name);
    fs::write(&source, STUB).unwrap();
    let status = Command::new(option_env!("RUSTC").unwrap_or("rustc"))
        .arg(&source)
        .arg("-o")
        .arg(&stub)
        .status()
        .expect("rustc must run");
    assert!(status.success(), "could not build the stand-in");
    stub
}

fn git(repo: &Path, args: &[&str]) {
    let status = Command::new("git")
        .args(args)
        .current_dir(repo)
        .status()
        .expect("git must run");
    assert!(status.success(), "git {args:?} failed");
}

/// `app.py` is tracked, `new.py` is untracked and `skip.log` is ignored.
fn repository(directory: &Path) -> PathBuf {
    let repo = directory.join("repo");
    fs::create_dir(&repo).unwrap();
    fs::write(repo.join("app.py"), "foo()\n").unwrap();
    fs::write(repo.join("new.py"), "x = 1\n").unwrap();
    fs::write(repo.join("skip.log"), "x\n").unwrap();
    fs::write(repo.join(".gitignore"), "*.log\n").unwrap();
    git(&repo, &["init", "-q"]);
    git(&repo, &["add", "app.py", ".gitignore"]);
    repo
}

fn apply(repo: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_tg"));
    command
        .current_dir(repo)
        .args(["run", "--lang", "python", "--pattern", "foo()"])
        .args([
            "--rewrite",
            "bar()",
            "--apply",
            "--checkpoint",
            "--json",
            ".",
        ]);
    command
}

fn checkpoint(output: &Output) -> Value {
    assert!(
        output.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    let payload: Value = serde_json::from_slice(&output.stdout).unwrap();
    payload["checkpoint"].clone()
}

fn assert_refused(repo: &Path, output: &Output, reason: &str) {
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success(), "stderr={stderr}");
    assert!(stderr.contains(reason), "stderr={stderr}");
    assert_eq!(fs::read_to_string(repo.join("app.py")).unwrap(), "foo()\n");
    assert!(!repo.join(".tensor-grep").exists());
}

#[test]
fn metadata_naming_another_computer_starts_no_git() {
    let dir = tempdir().unwrap();
    let repo = dir.path().join("repo");
    fs::create_dir(&repo).unwrap();
    fs::write(repo.join("app.py"), "foo()\n").unwrap();
    fs::write(repo.join(".git"), "gitdir: //host.invalid/share\n").unwrap();
    let bin = dir.path().join("bin");
    fs::create_dir(&bin).unwrap();
    build_stub(&bin, "git.exe");
    let marker = dir.path().join("marker");
    let mut path = vec![bin];
    path.extend(std::env::split_paths(&std::env::var_os("PATH").unwrap()));

    let output = apply(&repo)
        .env("PATH", std::env::join_paths(path).unwrap())
        .env("TG_TEST_MARKER", &marker)
        .output()
        .unwrap();

    assert!(!marker.exists(), "git was started");
    assert_refused(&repo, &output, "names a path on another drive or computer");
}

#[test]
fn a_check_that_cannot_run_refuses_the_checkpoint() {
    let dir = tempdir().unwrap();
    let repo = repository(dir.path());
    let python = build_stub(dir.path(), "python.exe");

    let output = apply(&repo)
        .env("TG_SIDECAR_PYTHON", python)
        .output()
        .unwrap();

    assert_refused(&repo, &output, "git was not started");
}

#[test]
fn a_project_without_git_metadata_needs_no_check() {
    let dir = tempdir().unwrap();
    let repo = dir.path().join("plain");
    fs::create_dir(&repo).unwrap();
    fs::write(repo.join("app.py"), "foo()\n").unwrap();
    let python = build_stub(dir.path(), "python.exe");

    let output = apply(&repo)
        .env("TG_SIDECAR_PYTHON", python)
        .output()
        .unwrap();

    assert_eq!(checkpoint(&output)["mode"], "filesystem-snapshot");
}

#[test]
fn an_ordinary_repository_keeps_the_git_snapshot() {
    let dir = tempdir().unwrap();
    let repo = repository(dir.path());

    let summary = checkpoint(&apply(&repo).output().unwrap());

    assert_eq!(summary["mode"], "git-worktree-snapshot");
    // .gitignore, app.py, new.py
    assert_eq!(summary["file_count"], 3);
}

#[test]
fn a_project_filter_does_not_stop_the_checkpoint() {
    let dir = tempdir().unwrap();
    let repo = repository(dir.path());
    fs::write(repo.join(".gitattributes"), "*.py filter=mine\n").unwrap();
    git(&repo, &["config", "filter.mine.clean", "cat"]);

    let summary = checkpoint(&apply(&repo).output().unwrap());

    assert_eq!(summary["mode"], "git-worktree-snapshot");
    assert_eq!(summary["file_count"], 4);
}
