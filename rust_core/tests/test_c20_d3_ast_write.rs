//! Cycle 20 slice D3: AST write-path regressions, driven through the `tg` binary.
#![allow(dead_code)]

use std::fs;
use std::path::Path;
use std::process::{Command, Output};

use serde_json::{json, Value};

#[path = "common/ast_rewrite_helpers.rs"]
mod common;
use common::*;

const PY_SOURCE: &str = "if x:\n    go()\nelse:\n    keep()\n";
const PY_EXPECTED: &str = "if not x:\n    go()\nelse:\n    keep()\n";
const PY_PATTERN: &str = "if $A:\n    $B";
const PY_REWRITE: &str = "if not $A:\n    $B";

fn run_rewrite(lang: &str, rewrite: &str, pattern: &str, flags: &[&str], file: &Path) -> Output {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["run", "--lang", lang, "--rewrite", rewrite])
        .args(flags)
        .arg(pattern)
        .arg(file)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    output
}

#[test]
fn d3_01_python_rewrite_keeps_else_branch() {
    let (_dir, file) = write_source_file("py", PY_SOURCE);

    run_rewrite(
        "python",
        PY_REWRITE,
        PY_PATTERN,
        &["--apply", "--json"],
        &file,
    );

    assert_eq!(fs::read_to_string(&file).unwrap(), PY_EXPECTED);
}

#[test]
fn d3_01_js_rewrite_keeps_trailing_semicolon() {
    let (_dir, file) = write_source_file("js", "const x = foo();\n");

    run_rewrite(
        "javascript",
        "const $A = bar()",
        "const $A = foo()",
        &["--apply", "--json"],
        &file,
    );

    assert_eq!(fs::read_to_string(&file).unwrap(), "const x = bar();\n");
}

#[test]
fn d3_01_batch_rewrite_keeps_else_branch() {
    let (dir, file) = write_source_file("py", PY_SOURCE);
    let config = write_batch_config(
        dir.path(),
        &json!({
            "rewrites": [
                {"pattern": PY_PATTERN, "replacement": PY_REWRITE, "lang": "python"}
            ]
        }),
    );

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["run", "--batch-rewrite"])
        .arg(&config)
        .args(["--apply", "--json"])
        .arg(&file)
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(fs::read_to_string(&file).unwrap(), PY_EXPECTED);
}

#[test]
fn d3_01_plan_original_text_equals_byte_range_slice() {
    let (_dir, file) = write_source_file("py", PY_SOURCE);

    let output = run_rewrite("python", PY_REWRITE, PY_PATTERN, &["--json"], &file);

    let plan: Value = serde_json::from_slice(&output.stdout).unwrap();
    let edits = plan["edits"].as_array().unwrap();
    assert!(!edits.is_empty(), "plan={plan}");
    let bytes = fs::read(&file).unwrap();
    for edit in edits {
        let start = edit["byte_range"]["start"].as_u64().unwrap() as usize;
        let end = edit["byte_range"]["end"].as_u64().unwrap() as usize;
        let original = edit["original_text"].as_str().unwrap();
        assert_eq!(&bytes[start..end], original.as_bytes());
        assert!(!original.contains("else"), "original_text={original:?}");
    }
}

#[test]
fn d3_01_bom_file_rewrite_keeps_else_branch() {
    let source = format!("\u{feff}{PY_SOURCE}");
    let (_dir, file) = write_source_file("py", &source);

    run_rewrite(
        "python",
        PY_REWRITE,
        PY_PATTERN,
        &["--apply", "--json"],
        &file,
    );

    assert_eq!(
        fs::read(&file).unwrap(),
        format!("\u{feff}{PY_EXPECTED}").into_bytes()
    );
}
