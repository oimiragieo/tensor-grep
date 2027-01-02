"""Review findings on the Rust caller, reference and symbol-kind changes."""

import pytest

from tensor_grep.cli import repo_map

pytest.importorskip("tree_sitter_rust")
pytest.importorskip("tree_sitter_javascript")
pytest.importorskip("tree_sitter_typescript")


def _write(root, name, source):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8", newline="\n")
    return path


def _lines(rows, name=""):
    return sorted(row["line"] for row in rows if row["file"].endswith(name))


def _callers(root, symbol):
    return repo_map.build_symbol_callers(symbol, root)["callers"]


def _refs(root, symbol):
    return repo_map.build_symbol_refs(symbol, root)["references"]


@pytest.mark.parametrize(
    "body",
    [
        "helper($x)",
        "$crate::a::helper($x)",
        "$s.helper(1)",
        "$( helper($x); )*",
        "$( assert!(helper($x)); )*",
    ],
)
def test_call_in_a_macro_rules_body_is_a_caller(tmp_path, body):
    _write(
        tmp_path,
        "lib.rs",
        f"fn helper(x: i32) {{}}\nfn t() {{ helper(0); }}\n"
        f"macro_rules! m {{\n ($s:expr, $($x:expr),*) => {{\n  {body}\n }};\n}}\n",
    )

    assert _lines(_callers(tmp_path, "helper")) == [2, 5]


def test_macro_rules_pattern_is_not_a_call(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "fn helper() {}\nfn t() { helper(); }\nmacro_rules! m {\n"
        " (helper($x:expr)) => { $x };\n}\n",
    )

    assert _lines(_callers(tmp_path, "helper")) == [2]


def test_turbofish_method_in_a_chain_is_reported_on_its_own_line(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "fn parse() {}\nfn t(s: &str) {\n    s\n        .trim()\n        .parse::<usize>();\n}\n",
    )

    assert _lines(_callers(tmp_path, "parse")) == [5]
    assert _lines(_refs(tmp_path, "parse")) == [5]


@pytest.mark.parametrize("name", ["default", "union"])
def test_contextual_keyword_method_called_inside_a_macro(tmp_path, name):
    _write(
        tmp_path,
        "lib.rs",
        f"fn {name}() {{}}\nfn t() {{\n    {name}();\n    assert_eq!(T::{name}(), x.{name}());\n}}\n",
    )

    assert set(_lines(_callers(tmp_path, name))) == {3, 4}
