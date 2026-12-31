//! `tg run --apply --checkpoint` must not run a git supplied by the repository it rewrites.
#![cfg(windows)]

use serde_json::Value;
use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use tempfile::tempdir;

/// A stand-in `git.exe` that only appends to the file named by `TG_TEST_MARKER`.
const STUB: &str = r#"
use std::io::Write;
fn main() {
    let marker = std::env::var_os("TG_TEST_MARKER").expect("TG_TEST_MARKER");
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(marker)
        .expect("open marker");
    writeln!(file, "ran").expect("write marker");
    std::process::exit(1);
}
"#;

fn build_stub(directory: &Path) -> PathBuf {
    let source = directory.join("stub.rs");
    let stub = directory.join("git.exe");
    fs::write(&source, STUB).unwrap();
    let status = Command::new(option_env!("RUSTC").unwrap_or("rustc"))
        .arg(&source)
        .arg("-o")
        .arg(&stub)
        .status()
        .expect("rustc must run");
    assert!(status.success(), "could not build the stand-in git");
    stub
}

/// A committed repository with the stand-in git planted, untracked, in `tools`.
fn repository(directory: &Path) -> PathBuf {
    let repo = directory.join("repo");
    fs::create_dir_all(repo.join("tools")).unwrap();
    fs::write(repo.join("app.py"), "foo()\n").unwrap();
    for args in [
        &["init", "-q"][..],
        &["config", "user.email", "tg@example.com"],
        &["config", "user.name", "tensor-grep"],
        &["add", "app.py"],
        &["commit", "-q", "-m", "init"],
    ] {
        let status = Command::new("git")
            .args(args)
            .current_dir(&repo)
            .status()
            .expect("git must run");
        assert!(status.success(), "git {args:?} failed");
    }
    fs::copy(build_stub(directory), repo.join("tools").join("git.exe")).unwrap();
    repo
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .to_path_buf()
}

fn repo_python() -> PathBuf {
    repo_root().join(".venv").join("Scripts").join("python.exe")
}

fn apply_with_checkpoint(repo: &Path, path: OsString, marker: &Path) -> Output {
    Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(repo)
        .env("PATH", path)
        .env("TG_TEST_MARKER", marker)
        .env("PYTHONPATH", repo_root().join("src"))
        .env("TG_SIDECAR_PYTHON", repo_python())
        .env_remove("VIRTUAL_ENV")
        .args([
            "run",
            "--lang",
            "python",
            "--pattern",
            "foo()",
            "--rewrite",
            "bar()",
            "--apply",
            "--checkpoint",
            "--json",
            ".",
        ])
        .output()
        .expect("tg run must execute")
}

fn checkpoint_mode(output: &Output) -> String {
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "stderr={stderr}");
    let payload: Value = serde_json::from_slice(&output.stdout).expect("valid json");
    payload["checkpoint"]["mode"]
        .as_str()
        .unwrap_or_default()
        .to_string()
}

#[test]
fn git_from_inside_the_repository_is_passed_over() {
    let dir = tempdir().unwrap();
    let repo = repository(dir.path());
    let marker = dir.path().join("marker");
    let inherited = std::env::var_os("PATH").unwrap_or_default();
    let path = std::env::join_paths(
        std::iter::once(repo.join("tools")).chain(std::env::split_paths(&inherited)),
    )
    .unwrap();

    let output = apply_with_checkpoint(&repo, path, &marker);

    assert!(!marker.exists(), "the repository's git ran");
    assert_eq!(checkpoint_mode(&output), "git-worktree-snapshot");
}

#[test]
fn only_a_repository_git_reads_as_not_installed_and_is_named() {
    let dir = tempdir().unwrap();
    let repo = repository(dir.path());
    let marker = dir.path().join("marker");

    let output = apply_with_checkpoint(&repo, repo.join("tools").into_os_string(), &marker);

    assert!(!marker.exists(), "the repository's git ran");
    assert_eq!(checkpoint_mode(&output), "filesystem-snapshot");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("ignored git at ") && stderr.contains(": inside the repository"),
        "stderr={stderr}"
    );
}
