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

fn assert_rewrite(
    lang: &str,
    ext: &str,
    source: &str,
    pattern: &str,
    rewrite: &str,
    expected: &str,
) {
    let (_dir, file) = write_source_file(ext, source);
    run_rewrite(lang, rewrite, pattern, &["--apply", "--json"], &file);
    assert_eq!(fs::read_to_string(&file).unwrap(), expected);
}

const PY_EMPTY_PATTERN: &str = "if $A:\n    $$$B\n    return $R";
const PY_EMPTY_REWRITE: &str = "if not $A:\n    $$$B\n    return $R";
const PY_EMPTY_SOURCE: &str = "if x:\n    return 1\nelse:\n    keep()\n";
// The whitespace-only line is how the upstream template renders an empty `$$$`.
const PY_EMPTY_EXPECTED: &str = "if not x:\n    \n    return 1\nelse:\n    keep()\n";
const JS_EMPTY_PATTERN: &str = "if ($A) { $$$B return $R }";
const JS_EMPTY_REWRITE: &str = "if (!$A) { $$$B return $R }";

#[test]
fn d3_01_empty_multi_capture_keeps_else_branch() {
    assert_rewrite(
        "python",
        "py",
        PY_EMPTY_SOURCE,
        PY_EMPTY_PATTERN,
        PY_EMPTY_REWRITE,
        PY_EMPTY_EXPECTED,
    );
}

#[test]
fn d3_01_batch_empty_multi_capture_keeps_else_branch() {
    let (dir, file) = write_source_file("py", PY_EMPTY_SOURCE);
    let config = write_batch_config(
        dir.path(),
        &json!({
            "rewrites": [
                {"pattern": PY_EMPTY_PATTERN, "replacement": PY_EMPTY_REWRITE, "lang": "python"}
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
    assert_eq!(fs::read_to_string(&file).unwrap(), PY_EMPTY_EXPECTED);
}

#[test]
fn d3_01_js_empty_multi_capture_keeps_else_branch() {
    assert_rewrite(
        "javascript",
        "js",
        "if (x) { return 1 } else { keep() }\n",
        JS_EMPTY_PATTERN,
        JS_EMPTY_REWRITE,
        "if (!x) {  return 1 } else { keep() }\n",
    );
}

#[test]
fn d3_01_js_nonempty_multi_capture_keeps_else_branch() {
    assert_rewrite(
        "javascript",
        "js",
        "if (x) { go(); return 1 } else { keep() }\n",
        JS_EMPTY_PATTERN,
        JS_EMPTY_REWRITE,
        "if (!x) { go(); return 1 } else { keep() }\n",
    );
}

#[test]
fn d3_01_whole_node_matches_still_rewrite() {
    assert_rewrite(
        "javascript",
        "js",
        "foo();\n",
        "foo($$$ARGS)",
        "bar($$$ARGS)",
        "bar();\n",
    );
    assert_rewrite(
        "javascript",
        "js",
        "setup(cb);\n",
        "setup($$$P, $L)",
        "init($L)",
        "init(cb);\n",
    );
}

#[test]
fn d3_01_repeated_metavar_after_multi_capture_replaces_whole_match() {
    assert_rewrite(
        "python",
        "py",
        "if c:\n    x\n    y\n    f(q)\n    f(x)\n",
        "if c:\n    $A\n    $$$B\n    f($A)",
        "if c:\n    f($A)",
        "if c:\n    f(x)\n",
    );
}

#[test]
fn d3_01_empty_nested_multi_capture_keeps_later_statement() {
    assert_rewrite(
        "python",
        "py",
        "def h():\n    g(last)\n    g(x, last)\n",
        "def h():\n    $$$E\n    g($$$P, last)",
        "def h():\n    $$$E\n    g2($$$P)",
        "def h():\n    \n    g2()\n    g(x, last)\n",
    );
}

#[test]
fn d3_01_span_ignores_trailing_children_of_a_later_sibling() {
    assert_rewrite(
        "python",
        "py",
        "def h():\n    if a:\n        done()\n    if a:\n        done()\n        extra()\n",
        "def h():\n    $$$PRE\n    if a:\n        done()",
        "def h():\n    $$$PRE\n    if not a:\n        done()",
        "def h():\n    \n    if not a:\n        done()\n    if a:\n        done()\n        extra()\n",
    );
}

#[test]
fn d3_01_if_nested_in_else_applies_both_edits() {
    let (_dir, file) = write_source_file(
        "py",
        "if x:\n    a()\nelse:\n    if y:\n        b()\n    else:\n        keep()\n",
    );
    run_rewrite(
        "python",
        PY_REWRITE,
        PY_PATTERN,
        &["--apply", "--verify", "--json"],
        &file,
    );
    assert_eq!(
        fs::read_to_string(&file).unwrap(),
        "if not x:\n    a()\nelse:\n    if not y:\n        b()\n    else:\n        keep()\n"
    );
}

// Owner decision O3: the source `;` is kept even though the rewrite supplies one (upstream parity).
#[test]
fn d3_01_rewrite_ending_in_semicolon_keeps_source_semicolon() {
    assert_rewrite(
        "javascript",
        "js",
        "function f(x) { if (x) return 1; else return 2; }\n",
        "return $A",
        "return wrap($A);",
        "function f(x) { if (x) return wrap(1);; else return wrap(2);; }\n",
    );
}

#[test]
fn d3_01_kind_changing_rewrite_keeps_trailing_else() {
    assert_rewrite(
        "python",
        "py",
        "if DEBUG:\n    go()\nelse:\n    keep()\n",
        "if DEBUG:\n    $B",
        "$B",
        "go()\nelse:\n    keep()\n",
    );
}

#[test]
fn d3_01_unnamed_syntax_inside_span_is_replaced() {
    assert_rewrite(
        "javascript",
        "js",
        "if (a) { if (b) { x() } else { keep() } }\n",
        "if ($A) { if ($B) { x() } }",
        "if ($A && $B) { x() }",
        "if (a && b) { x() }\n",
    );
}

#[test]
fn d3_01_zero_width_match_is_not_refused() {
    // The only named node of a blank JS file is a zero-width `program` at byte 2.
    assert_rewrite("javascript", "js", "\n\n", "$A", "X", "\n\nX");
}
