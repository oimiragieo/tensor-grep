//! A rewrite changes what the template names: the text of multi-line strings stays as it is,
//! moved code keeps its indentation style, and an unknown variable is an error.
use std::fs;
use std::process::Command;

use tempfile::tempdir;
use tensor_grep_rs::backend_ast::{AstBackend, BatchRewriteRule};

fn rewritten(ext: &str, lang: &str, source: &str, pattern: &str, template: &str) -> String {
    let dir = tempdir().unwrap();
    let file = dir.path().join(format!("fixture.{ext}"));
    fs::write(&file, source).unwrap();
    let plan = AstBackend::new()
        .plan_and_apply(pattern, template, lang, file.to_str().unwrap())
        .unwrap();
    assert_eq!(plan.total_edits, 1);
    fs::read_to_string(&file).unwrap()
}

#[test]
fn multi_line_strings_keep_their_text() {
    let python = "def f():\n    run(\"\"\"\nSELECT 1\n  FROM t\n\"\"\")\n";
    assert_eq!(
        rewritten("py", "python", python, "run($A)", "execute($A)"),
        python.replace("run", "execute")
    );
    let js = "function f() {\n    run(`\n a\n  b ${\nc}\n`);\n}\n";
    assert_eq!(
        rewritten("js", "javascript", js, "run($A)", "execute($A)"),
        js.replace("run", "execute")
    );
    // Also inside a block that moves.
    assert_eq!(
        rewritten(
            "py",
            "python",
            "if x:\n    s = \"\"\"\none\n    two\"\"\"\n    t = 2\n",
            "if $C:\n    $$$B",
            "$$$B",
        ),
        "s = \"\"\"\none\n    two\"\"\"\nt = 2\n"
    );
}

#[test]
fn moved_code_keeps_its_indentation() {
    let tabs = "def g():\n\tif x:\n\t\ts = 1\n\n\t\tfor i in t:\n\t\t\tu = 2\n";
    assert_eq!(
        rewritten(
            "py",
            "python",
            tabs,
            "if $C:\n    $$$B",
            "while $C:\n\t$$$B"
        ),
        tabs.replace("if x", "while x")
    );
    assert_eq!(
        rewritten("py", "python", tabs, "if $C:\n    $$$B", "$$$B"),
        "def g():\n\ts = 1\n\n\tfor i in t:\n\t\tu = 2\n"
    );
    assert_eq!(
        rewritten(
            "js",
            "javascript",
            "if (true) {\r\n  a(\r\n    1\r\n      + 2\r\n  )\r\n}\r\n",
            "a($B)",
            "c(\r\n  $B\r\n)",
        ),
        "if (true) {\r\n  c(\r\n    1\r\n      + 2\r\n  )\r\n}\r\n"
    );
    // Only the name changes, so a line with less indentation stays where it is.
    assert_eq!(
        rewritten(
            "py",
            "python",
            "def f():\n    a(1,\n  2)\n",
            "a($$$A)",
            "b($$$A)"
        ),
        "def f():\n    b(1,\n  2)\n"
    );
}

#[test]
fn code_between_the_parts_of_a_string_moves_along() {
    let source =
        "def f():\n    if x:\n        raise E(\n            \"a\"\n            \"b\"\n        )\n";
    assert_eq!(
        rewritten("py", "python", source, "if $C:\n    $$$B", "$$$B"),
        "def f():\n    raise E(\n        \"a\"\n        \"b\"\n    )\n"
    );
}

#[test]
fn a_name_used_for_one_and_for_many_keeps_both() {
    assert_eq!(
        rewritten(
            "py",
            "python",
            "foo(1, 2, 3)\n",
            "foo($A, $$$A)",
            "bar($$$A, $A)"
        ),
        "bar(2, 3, 1)\n"
    );
    // Nothing captured is not the same as no capture.
    assert_eq!(
        rewritten(
            "py",
            "python",
            "foo().bar(1)\n",
            "foo($$$A).bar($A)",
            "foo2($$$A).bar($A)",
        ),
        "foo2().bar(1)\n"
    );
}

#[test]
fn a_dollar_with_a_digit_is_plain_text() {
    assert_eq!(
        rewritten(
            "js",
            "javascript",
            "f(a);\n",
            "f($A)",
            "$A.replace(r, \"$1-$$2\")"
        ),
        "a.replace(r, \"$1-$$2\");\n"
    );
}

#[test]
fn an_unknown_variable_is_refused_before_anything_is_written() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("a.py");
    fs::write(&file, "foo(1, 2)\n").unwrap();
    for (pattern, template, name) in [
        ("foo($A, $B)", "bar($A, $C)", "$C"),
        ("foo($A, $B)", "$$$REST", "$$$REST"),
        ("foo($_A, $B)", "bar($_A, $B)", "$_A"),
        ("foo($$$)", "bar($$$)", "$$$"),
        ("foo($$$ARGS)", "bar($$$)", "$$$"),
    ] {
        let out = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args(["run", "--lang", "python", "-p", pattern, "-r", template])
            .arg("--apply")
            .arg(&file)
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(2), "{template}: {stderr}");
        assert!(stderr.contains(&format!("`{name}`")), "{stderr}");

        let rule = BatchRewriteRule {
            pattern: pattern.to_string(),
            replacement: template.to_string(),
            lang: "python".to_string(),
        };
        let error = AstBackend::new()
            .plan_and_apply_batch(&[rule], dir.path().to_str().unwrap())
            .unwrap_err();
        assert!(error.to_string().contains(name), "{error}");
    }
    assert_eq!(fs::read_to_string(&file).unwrap(), "foo(1, 2)\n");
}
