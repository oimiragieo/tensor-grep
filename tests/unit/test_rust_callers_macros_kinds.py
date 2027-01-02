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


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.rs", "fn ghost() {}\n/*\n ghost()\n*/\n"),
        ("a.js", "function ghost() {}\n/*\n ghost()\n*/\nconst t = `\n  ghost()\n`;\n"),
        ("a.ts", "function ghost(): void {}\n/*\n ghost()\n*/\nconst t = `\n  ghost()\n`;\n"),
    ],
)
def test_comment_and_template_mentions_are_not_callers_or_refs(tmp_path, name, source):
    _write(tmp_path, name, source)

    assert _caller_lines(tmp_path, "ghost") == []
    assert _ref_lines(tmp_path, "ghost") == []


def test_parsed_type_and_constructor_mentions_survive_without_the_fallback(tmp_path):
    _write(tmp_path, "a.js", "export class Box {}\n")
    _write(tmp_path, "b.js", "/* new Box() */\nconst b = new Box();\n")
    _write(tmp_path, "c.rs", "pub struct Crate;\n/* Crate */\nfn t(x: Crate) {}\n")

    assert _caller_lines(tmp_path, "Box") == [2]
    assert _ref_lines(tmp_path, "Box") == [2]
    assert _ref_lines(tmp_path, "Crate") == [3]


def test_unparseable_file_uses_the_fallback_without_the_parser_label(tmp_path):
    _write(tmp_path, "a.js", "function ghost() {}\n")
    _write(tmp_path, "b.js", "foo({\nghost()\n")

    rows = repo_map.build_symbol_callers("ghost", tmp_path)["callers"]

    assert [(row["line"], row["provenance"]) for row in rows] == [(2, "regex-heuristic")]


@pytest.mark.parametrize(
    ("symbol", "kind"),
    [
        ("MAX", "constant"),
        ("COUNT", "constant"),
        ("Alias", "type"),
        ("mac", "macro"),
        ("inner", "module"),
        ("Bits", "union"),
    ],
)
def test_rust_defs_and_source_find_the_kind(tmp_path, symbol, kind):
    _write(
        tmp_path,
        "lib.rs",
        "pub const MAX: i32 = 1;\nstatic COUNT: i32 = 2;\ntype Alias = i32;\n"
        "macro_rules! mac { () => {} }\nmod inner {}\nunion Bits { a: i32 }\n",
    )

    definitions = repo_map.build_symbol_defs(symbol, tmp_path)["definitions"]
    sources = repo_map.build_symbol_source(symbol, tmp_path)["sources"]

    assert [row["kind"] for row in definitions] == [kind]
    assert [row["kind"] for row in sources] == [kind]


def test_rust_macro_invocations_are_callers_of_a_macro_only(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "macro_rules! mac { () => {} }\nfn t() {\n mac!();\n assert!(mac!());\n}\n"
        "fn matches() {}\nfn u() {\n matches!(1, 1);\n}\n",
    )

    assert _caller_lines(tmp_path, "mac") == [3, 4]
    assert _caller_lines(tmp_path, "matches") == []
