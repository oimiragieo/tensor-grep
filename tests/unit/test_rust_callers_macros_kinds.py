"""Audit c43 N4, N5 and the Rust half of N7."""

import pytest

from tensor_grep.cli import repo_map

pytest.importorskip("tree_sitter_rust")
pytest.importorskip("tree_sitter_javascript")
pytest.importorskip("tree_sitter_typescript")


def _write(root, name, source):
    path = root / name
    path.write_text(source, encoding="utf-8", newline="\n")
    return path


def _caller_lines(root, symbol):
    return sorted(row["line"] for row in repo_map.build_symbol_callers(symbol, root)["callers"])


def _ref_lines(root, symbol):
    return sorted(row["line"] for row in repo_map.build_symbol_refs(symbol, root)["references"])


@pytest.mark.parametrize(
    "call",
    [
        "f::<i32>(2)",
        "a::f::<i32>(2)",
        "x.f::<i32>(2)",
        "assert_eq!(f(2), 2)",
        'println!("{}", f(2))',
        "assert_eq!(f::<Vec<i32>>(2), 2)",
        "assert!(x.f(2))",
        "outer!(inner!(a::f(2)))",
    ],
)
def test_rust_call_form_is_a_caller_beside_a_plain_call(tmp_path, call):
    _write(
        tmp_path, "lib.rs", f"pub fn f(x: i32) -> i32 {{ x }}\nfn t() {{\n f(1);\n {call};\n}}\n"
    )

    assert _caller_lines(tmp_path, "f") == [3, 4]


def test_rust_macro_text_that_is_not_a_call(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "pub fn f() {}\nfn t() {\n f();\n"
        ' println!("f()");\n assert!(true /* f() */);\n outer!(f!(1));\n m!(fn f(x));\n}\n'
        "#[cfg(f(test))]\nfn u() {}\n",
    )

    assert _caller_lines(tmp_path, "f") == [3]
