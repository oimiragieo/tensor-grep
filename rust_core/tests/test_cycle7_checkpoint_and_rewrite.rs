use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::Value;
use tempfile::tempdir;
use tensor_grep_rs::backend_ast::{AstBackend, BatchRewriteRule, MAX_REWRITE_FILE_BYTES};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .to_path_buf()
}

fn resolve_python() -> PathBuf {
    let root = repo_root();
    for candidate in [
        root.join(".venv").join("Scripts").join("python.exe"),
        root.join(".venv").join("bin").join("python"),
    ] {
        if candidate.exists() {
            return candidate;
        }
    }
    if let Ok(output) = Command::new("git")
        .args([
            "-C",
            root.to_str().unwrap(),
            "rev-parse",
            "--git-common-dir",
        ])
        .output()
    {
        if output.status.success() {
            let raw = String::from_utf8_lossy(&output.stdout).trim().to_string();
            let common = PathBuf::from(raw);
            let common_abs = if common.is_absolute() {
                common
            } else {
                root.join(common)
            };
            if let Some(main_root) = common_abs.parent() {
                for candidate in [
                    main_root.join(".venv").join("Scripts").join("python.exe"),
                    main_root.join(".venv").join("bin").join("python"),
                ] {
                    if candidate.exists() {
                        return candidate;
                    }
                }
            }
        }
    }
    PathBuf::from("python")
}

fn init_git_repo(repo: &Path) {
    for args in [
        vec!["init"],
        vec!["config", "user.email", "tg@example.com"],
        vec!["config", "user.name", "tensor-grep"],
        vec!["add", "."],
        vec!["commit", "-m", "init"],
    ] {
        let out = Command::new("git")
            .args(args)
            .current_dir(repo)
            .output()
            .expect("git must execute");
        assert!(
            out.status.success(),
            "git failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
    }
}

#[cfg(windows)]
#[test]
fn c7_01_native_git_root_checkpoint_roundtrips_with_python_undo() {
    if Command::new("git").arg("--version").output().is_err() {
        return;
    }

    let dir = tempdir().unwrap();
    let repo = dir.path().join("repo");
    fs::create_dir_all(repo.join("pkg")).unwrap();
    let target_file = repo.join("pkg").join("app.py");
    fs::write(&target_file, "foo()\n").unwrap();
    init_git_repo(&repo);

    let apply_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(&repo)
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
        .expect("tg run must execute");
    assert!(
        apply_out.status.success(),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&apply_out.stdout),
        String::from_utf8_lossy(&apply_out.stderr)
    );
    let payload: Value = serde_json::from_slice(&apply_out.stdout).expect("valid json");
    let checkpoint = &payload["checkpoint"];
    assert_eq!(
        checkpoint["mode"], "git-worktree-snapshot",
        "payload={payload}"
    );
    let checkpoint_id = checkpoint["checkpoint_id"].as_str().unwrap();
    assert_eq!(fs::read_to_string(&target_file).unwrap(), "bar()\n");

    let python = resolve_python();
    let undo_out = Command::new(&python)
        .current_dir(&repo)
        .args([
            "-m",
            "tensor_grep",
            "checkpoint",
            "undo",
            checkpoint_id,
            ".",
        ])
        .env("PYTHONPATH", repo_root().join("src"))
        .env("TG_DISABLE_NATIVE_TG", "1")
        .output()
        .expect("python checkpoint undo must execute");
    assert_eq!(
        undo_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&undo_out.stdout),
        String::from_utf8_lossy(&undo_out.stderr)
    );
    assert_eq!(fs::read_to_string(&target_file).unwrap(), "foo()\n");

    // Negative/control arm: subdirectory inside the same git repo stays filesystem-snapshot
    let sub_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(&repo)
        .args([
            "run",
            "--lang",
            "python",
            "--pattern",
            "foo()",
            "--rewrite",
            "baz()",
            "--apply",
            "--checkpoint",
            "--json",
            "pkg",
        ])
        .output()
        .expect("tg run on subdir must execute");
    assert!(sub_out.status.success());
    let sub_payload: Value = serde_json::from_slice(&sub_out.stdout).expect("valid json");
    assert_eq!(
        sub_payload["checkpoint"]["mode"], "filesystem-snapshot",
        "sub_payload={sub_payload}"
    );
}

#[test]
fn c7_02_plan_rewrites_fails_closed_on_oversized_file() {
    let dir = tempdir().unwrap();
    let small = dir.path().join("small.py");
    let big = dir.path().join("oversized.py");
    fs::write(&small, "foo()\n").unwrap();
    {
        let mut f = fs::File::create(&big).unwrap();
        f.write_all(b"foo()\n").unwrap();
        f.set_len(MAX_REWRITE_FILE_BYTES + 1).unwrap();
    }

    let backend = AstBackend::new();
    let err = backend
        .plan_rewrites("foo()", "bar()", "python", dir.path().to_str().unwrap())
        .expect_err("oversized file must fail rewrite planning closed");
    let msg = format!("{err:#}");
    assert!(
        msg.contains("exceeds") && msg.contains(&MAX_REWRITE_FILE_BYTES.to_string()),
        "unexpected error: {msg}"
    );

    let cli_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--lang",
            "python",
            "--pattern",
            "foo()",
            "--rewrite",
            "bar()",
            "--json",
            dir.path().to_str().unwrap(),
        ])
        .output()
        .expect("tg run must execute");
    assert_eq!(
        cli_out.status.code(),
        Some(2),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&cli_out.stdout),
        String::from_utf8_lossy(&cli_out.stderr)
    );
    assert!(
        cli_out.stdout.is_empty(),
        "failed plan must not emit RewritePlan JSON: {}",
        String::from_utf8_lossy(&cli_out.stdout)
    );

    // Control arm: removing the oversized file allows clean planning & rewrite
    fs::remove_file(&big).unwrap();
    let plan = backend
        .plan_rewrites("foo()", "bar()", "python", dir.path().to_str().unwrap())
        .unwrap();
    assert_eq!(plan.total_files_scanned, 1);
    assert_eq!(plan.total_edits, 1);
}

#[test]
fn c7_02_plan_and_apply_preflights_oversized_files_before_mutating_disk() {
    let dir = tempdir().unwrap();
    let small = dir.path().join("small.py");
    let big_py = dir.path().join("oversized.py");
    fs::write(&small, "foo()\n").unwrap();
    {
        let mut f = fs::File::create(&big_py).unwrap();
        f.write_all(b"foo()\n").unwrap();
        f.set_len(MAX_REWRITE_FILE_BYTES + 1).unwrap();
    }

    let backend = AstBackend::new();
    let err = backend
        .plan_and_apply("foo()", "bar()", "python", dir.path().to_str().unwrap())
        .expect_err("one-shot apply must fail closed when any file exceeds limit");
    let msg = format!("{err:#}");
    assert!(
        msg.contains("exceeds") && msg.contains(&MAX_REWRITE_FILE_BYTES.to_string()),
        "unexpected error: {msg}"
    );
    assert_eq!(
        fs::read_to_string(&small).unwrap(),
        "foo()\n",
        "small.py must remain unmodified when oversized.py fails preflight"
    );

    // Multi-language batch control: python small.py + javascript oversized.js
    fs::remove_file(&big_py).unwrap();
    let big_js = dir.path().join("oversized.js");
    {
        let mut f = fs::File::create(&big_js).unwrap();
        f.write_all(b"foo();\n").unwrap();
        f.set_len(MAX_REWRITE_FILE_BYTES + 1).unwrap();
    }
    let rules = vec![
        BatchRewriteRule {
            pattern: "foo()".to_string(),
            replacement: "bar()".to_string(),
            lang: "python".to_string(),
        },
        BatchRewriteRule {
            pattern: "foo()".to_string(),
            replacement: "baz()".to_string(),
            lang: "javascript".to_string(),
        },
    ];
    let batch_err = backend
        .plan_and_apply_batch(&rules, dir.path().to_str().unwrap())
        .expect_err("batch apply must fail closed across all languages before any write");
    let batch_msg = format!("{batch_err:#}");
    assert!(
        batch_msg.contains("exceeds") && batch_msg.contains(&MAX_REWRITE_FILE_BYTES.to_string()),
        "unexpected batch error: {batch_msg}"
    );
    assert_eq!(
        fs::read_to_string(&small).unwrap(),
        "foo()\n",
        "earlier language python file must remain untouched when later language js file is oversized"
    );

    // Positive control: replacing oversized.js with an exact-limit binary/empty file succeeds and rewrites small.py
    fs::remove_file(&big_js).unwrap();
    let exact_js = dir.path().join("exact_limit.js");
    fs::File::create(&exact_js)
        .unwrap()
        .set_len(MAX_REWRITE_FILE_BYTES)
        .unwrap();
    let ok_plan = backend
        .plan_and_apply_batch(&rules, dir.path().to_str().unwrap())
        .expect("exact-limit file must not trip the >MAX_REWRITE_FILE_BYTES gate");
    assert_eq!(ok_plan.total_edits, 1);
    assert_eq!(fs::read_to_string(&small).unwrap(), "bar()\n");
}
