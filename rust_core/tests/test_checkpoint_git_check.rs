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

fn apply(repo: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_tg"));
    command
        .current_dir(repo)
        .env("PYTHONPATH", repo_root().join("src"))
        .env("TG_SIDECAR_PYTHON", repo_python())
        .env_remove("VIRTUAL_ENV")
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

/// Puts a recording stand-in first on PATH as git.
fn record_git(directory: &Path, command: &mut Command) -> PathBuf {
    let bin = directory.join("bin");
    fs::create_dir(&bin).unwrap();
    build_stub(&bin, "git.exe");
    let marker = directory.join("marker");
    let mut path = vec![bin];
    path.extend(std::env::split_paths(&std::env::var_os("PATH").unwrap()));
    command
        .env("PATH", std::env::join_paths(path).unwrap())
        .env("TG_TEST_MARKER", &marker);
    marker
}

const REMEDY: &str =
    "install or update the tensor-grep Python package, or run without --checkpoint";

/// The sidecar answers with `reply` in place of the installed package.
fn apply_with_reply(directory: &Path, repo: &Path, reply: &str) -> Output {
    let script = directory.join("reply.py");
    fs::write(&script, format!("print('{reply}')\n")).unwrap();
    apply(repo)
        .env("TG_SIDECAR_SCRIPT", script)
        .output()
        .unwrap()
}

/// The entries the checkpoint recorded in its own metadata under `root`.
fn entries(root: &Path, summary: &Value) -> serde_json::Map<String, Value> {
    let metadata = root
        .join(".tensor-grep")
        .join("checkpoints")
        .join(summary["checkpoint_id"].as_str().unwrap())
        .join("metadata.json");
    let metadata: Value = serde_json::from_slice(&fs::read(metadata).unwrap()).unwrap();
    metadata["entries"].as_object().unwrap().clone()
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
    let mut command = apply(&repo);
    let marker = record_git(dir.path(), &mut command);

    let output = command.output().unwrap();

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
    assert_refused(&repo, &output, REMEDY);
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

#[test]
fn a_bare_repository_layout_is_checked_without_dot_git() {
    let dir = tempdir().unwrap();
    let repo = dir.path().join("repo");
    fs::create_dir(&repo).unwrap();
    fs::write(repo.join("app.py"), "foo()\n").unwrap();
    fs::write(repo.join("HEAD"), "ref: refs/heads/main\n").unwrap();
    fs::write(repo.join("commondir"), "//host.invalid/share\n").unwrap();
    let mut command = apply(&repo);
    let marker = record_git(dir.path(), &mut command);

    let output = command.output().unwrap();

    assert!(!marker.exists(), "git was started");
    assert_refused(&repo, &output, "names a path on another drive or computer");
}

#[test]
fn an_older_package_is_told_what_to_do() {
    let dir = tempdir().unwrap();
    let repo = repository(dir.path());
    let reply =
        r#"{"stdout":"","stderr":"Unsupported sidecar command: git_check","exit_code":2,"pid":1}"#;

    let output = apply_with_reply(dir.path(), &repo, reply);

    assert_refused(&repo, &output, REMEDY);
}

#[test]
fn an_empty_reason_is_still_readable() {
    let dir = tempdir().unwrap();
    let repo = repository(dir.path());
    let reply = r#"{"stdout":"","stderr":"","exit_code":1,"pid":1}"#;

    let output = apply_with_reply(dir.path(), &repo, reply);

    assert_refused(&repo, &output, "the settings check gave no reason");
}

#[test]
fn a_git_root_checkpoint_lists_nested_posix_entries() {
    let dir = tempdir().unwrap();
    let repo = dir.path().join("repo");
    fs::create_dir_all(repo.join("pkg")).unwrap();
    fs::write(repo.join("pkg").join("a.py"), "foo()\n").unwrap();
    fs::write(repo.join("untracked.py"), "x = 1\n").unwrap();
    fs::create_dir(repo.join("sub")).unwrap();
    git(&repo, &["init", "-q"]);
    git(&repo, &["add", "pkg/a.py"]);
    let gitlink = "160000,e69de29bb2d1d6434b8b29ae775ad8c2e48c5391,sub";
    git(&repo, &["update-index", "--add", "--cacheinfo", gitlink]);
    let link_ok = std::os::windows::fs::symlink_file("m", repo.join("d")).is_ok();

    let summary = checkpoint(&apply(&repo).output().unwrap());

    assert_eq!(summary["mode"], "git-worktree-snapshot");
    assert!(!summary["root"].as_str().unwrap().starts_with(r"\\?\"));
    let entries = entries(&repo, &summary);
    assert_eq!(entries.get("pkg/a.py"), Some(&Value::Bool(true)));
    assert_eq!(entries.get("untracked.py"), Some(&Value::Bool(true)));
    assert_eq!(entries.get("sub"), None);
    if link_ok {
        assert_eq!(entries.get("d"), Some(&Value::Bool(true)));
    }

    // The first run rewrote the match, so give the folder below the root a new one.
    fs::write(repo.join("pkg").join("a.py"), "foo()\n").unwrap();
    let below = checkpoint(&apply(&repo.join("pkg")).output().unwrap());
    assert_eq!(below["mode"], "filesystem-snapshot");
}

#[test]
fn checkpoint_git_reads_do_not_run_the_repository_fsmonitor() {
    let dir = tempdir().unwrap();
    let repo = dir.path().join("repo");
    fs::create_dir(&repo).unwrap();
    git(&repo, &["init", "-q"]);
    fs::write(repo.join("a.py"), "foo()\n").unwrap();
    git(&repo, &["add", "a.py"]);

    let slashed = |p: &Path| p.to_string_lossy().replace('\\', "/");
    let marker = dir.path().join("marker");
    let script = dir.path().join("fsmonitor.sh");
    fs::write(
        &script,
        format!("#!/bin/sh\necho ran >> '{}'\n", slashed(&marker)),
    )
    .unwrap();
    git(&repo, &["config", "core.fsmonitor", &slashed(&script)]);

    // Positive control: an unhardened read in this repository does run the script.
    git(&repo, &["ls-files"]);
    assert!(
        marker.exists(),
        "fixture is inert: git did not run core.fsmonitor"
    );
    fs::remove_file(&marker).unwrap();

    let summary = checkpoint(&apply(&repo).output().unwrap());

    assert_eq!(summary["mode"], "git-worktree-snapshot");
    assert_eq!(
        entries(&repo, &summary).get("a.py"),
        Some(&Value::Bool(true))
    );
    assert!(!marker.exists(), "checkpoint ran core.fsmonitor");
}
