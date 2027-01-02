"""Calls inside attributes, format-string captures, and the messages around them."""

import time

import pytest

from tensor_grep.cli import lsp_rename_spans, output_envelope, repo_map, repo_map_rust_modules

pytest.importorskip("tree_sitter_rust")


def _write(root, name, source):
    (root / name).write_text(source, encoding="utf-8", newline="\n")


def _rows(root, symbol, builder, key):
    return sorted(
        (row["file"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1], row["line"])
        for row in builder(symbol, root)[key]
    )


def _callers(root, symbol):
    return _rows(root, symbol, repo_map.build_symbol_callers, "callers")


def _refs(root, symbol):
    return _rows(root, symbol, repo_map.build_symbol_refs, "references")


@pytest.mark.parametrize(
    "attribute",
    [
        "arg(default_value_t = port())",
        "arg(long, default_value_t = Config::port())",
        "arg(default_value_t = Some(port()))",
        "arg(default_value_t = port::<u8>(), long)",
        "test_case(port(1) => 2)",
        'case::named(port(1), "x")',
    ],
)
def test_call_inside_an_attribute_is_a_caller(tmp_path, attribute):
    _write(tmp_path, "a.rs", "pub fn port() -> u16 { 1 }\n")
    _write(tmp_path, "b.rs", f"struct S {{\n    #[{attribute}]\n    p: u16,\n}}\n")

    assert _callers(tmp_path, "port") == [("b.rs", 2)]


@pytest.mark.parametrize(
    ("name", "attribute"),
    [
        ("all", "cfg(all(unix))"),
        ("any", "cfg_attr(any(unix, windows), allow(dead_code))"),
        ("derive", "derive(Debug)"),
        ("command", 'command(name = "x")'),
        ("link", 'link(name = "k")'),
        ("skip", "arg(long = LONG, skip(1))"),
    ],
)
def test_attribute_names_are_not_calls(tmp_path, name, attribute):
    _write(tmp_path, "a.rs", f"pub fn {name}() {{}}\n")
    _write(tmp_path, "b.rs", f"#[{attribute}]\nstruct S;\n")

    assert _callers(tmp_path, name) == []


def _plan(root, symbol, **limits):
    current = repo_map.build_repo_map(root)
    messages = []
    plan = lsp_rename_spans.build_native_rename_plan(
        workspace_root=root,
        current_repo_map=current,
        defs_payload=repo_map.build_symbol_defs_from_map(current, symbol),
        refs_payload=repo_map.build_symbol_refs_from_map(current, symbol),
        symbol=symbol,
        open_buffers={},
        new_name="renamed",
        notify=messages.append,
        **limits,
    )
    return plan, messages


@pytest.mark.parametrize(
    "literal",
    ['"{Name}"', '"v={Name:?}"', 'r"{Name}"', 'r#"{Name:>4}"#', '"{{{Name}}}"'],
)
def test_format_capture_refuses_a_rename(tmp_path, literal):
    _write(
        tmp_path,
        "lib.rs",
        f"struct Name;\nfn t() {{\n    println!({literal});\n}}\n",
    )

    plan, messages = _plan(tmp_path, "Name")

    assert plan is None
    assert "lib.rs:3 " in messages[0]


def test_escaped_braces_do_not_refuse_a_rename(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        'struct Name;\nfn t() {\n    println!("{{Name}}");\n}\n',
    )

    plan, messages = _plan(tmp_path, "Name")

    assert plan is not None
    assert messages == []


@pytest.mark.parametrize(
    "literal", ['"{MAX_RETRY}"', '"{MAX_RETRY:>3}"', 'r"{MAX_RETRY}"', 'r#"{MAX_RETRY}"#']
)
def test_constant_used_only_in_a_format_string_is_referenced(tmp_path, literal):
    _write(tmp_path, "a.rs", "pub const MAX_RETRY: u8 = 3;\n")
    _write(
        tmp_path,
        "b.rs",
        f"use crate::a::MAX_RETRY;\nfn t() {{\n    println!({literal});\n}}\n",
    )

    assert _refs(tmp_path, "MAX_RETRY") == [("b.rs", 1), ("b.rs", 3)]
    assert _callers(tmp_path, "MAX_RETRY") == []


@pytest.mark.parametrize(
    "line", ['println!("{{MAX_RETRY}}");', 'log("{MAX_RETRY}");', 'println!("MAX_RETRY");']
)
def test_text_that_is_not_a_capture_is_not_a_reference(tmp_path, line):
    _write(tmp_path, "a.rs", "pub const MAX_RETRY: u8 = 3;\n")
    _write(tmp_path, "b.rs", f"fn t() {{\n    {line}\n}}\n")

    assert _refs(tmp_path, "MAX_RETRY") == []


def test_captured_local_is_not_a_reference_to_a_function(tmp_path):
    _write(tmp_path, "a.rs", "pub fn port() {}\n")
    _write(tmp_path, "b.rs", 'fn t() {\n    let port = 1;\n    println!("{port}");\n}\n')

    assert ("b.rs", 3) not in _refs(tmp_path, "port")


def test_rename_over_the_size_limit_says_so(tmp_path):
    _write(tmp_path, "lib.rs", "fn helper() {}\nfn t() { helper(); }\n")
    _write(tmp_path, "big.rs", "// x\n" * 1000)

    plan, messages = _plan(tmp_path, "helper", max_file_bytes=1000)

    assert plan is None
    assert "size limit" in messages[0]
    assert "big.rs" in messages[0]


def test_zero_callers_note_does_not_promise_comments_from_refs():
    assert "comments" in output_envelope._ZERO_CALLERS_CAVEAT


def test_diff_impact_counts_a_constant_used_only_in_a_format_string(tmp_path):
    from test_rust_navigation_review import _diff_after

    files = {
        "src/lib.rs": "pub const LIMIT: usize = 1;\n",
        "src/user.rs": 'pub fn show() {\n    println!("{LIMIT}");\n}\n',
    }

    payload = _diff_after(tmp_path, files, "= 1", "= 2")

    assert [caller["file"].replace("\\", "/") for caller in payload["callers"]] == ["src/user.rs"]


_WIDTH_FORMS = ['"{x:>MAX$}"', '"{:MAX$}"', '"{:.MAX$}"', '"{x:>W$.MAX$}"', 'r"{:0MAX$}"']


@pytest.mark.parametrize("literal", _WIDTH_FORMS)
def test_width_or_precision_capture_of_a_constant_is_referenced(tmp_path, literal):
    _write(tmp_path, "a.rs", "pub const MAX: usize = 3;\n")
    _write(tmp_path, "b.rs", f"fn t() {{\n    println!({literal}, 1);\n}}\n")

    assert _refs(tmp_path, "MAX") == [("b.rs", 2)]


@pytest.mark.parametrize("literal", _WIDTH_FORMS)
def test_width_or_precision_capture_refuses_a_rename(tmp_path, literal):
    _write(
        tmp_path,
        "lib.rs",
        f"struct MAX;\nfn t() {{\n    println!({literal}, 1);\n}}\n",
    )

    plan, messages = _plan(tmp_path, "MAX")

    assert plan is None
    assert "lib.rs:3 " in messages[0]


@pytest.mark.parametrize("literal", ['"{{x:>MAX$}}"', '"{x:>MAXIMUM$}"', '"{x} costs MAX$"'])
def test_text_near_a_width_is_not_a_capture(tmp_path, literal):
    _write(tmp_path, "a.rs", "pub const MAX: usize = 3;\n")
    _write(tmp_path, "b.rs", f"fn t() {{\n    println!({literal});\n}}\n")

    assert _refs(tmp_path, "MAX") == []


@pytest.mark.parametrize("attribute", ['error("over {MAX}")', 'error("{0:>MAX$}")'])
def test_capture_in_an_attribute_string_is_referenced(tmp_path, attribute):
    _write(tmp_path, "a.rs", "pub const MAX: usize = 3;\n")
    _write(tmp_path, "b.rs", f"#[{attribute}]\nstruct Failed(u8);\n")

    assert _refs(tmp_path, "MAX") == [("b.rs", 1)]


@pytest.mark.parametrize("unit", ["{", "{x:"])
def test_capture_pattern_is_linear(unit):
    pattern = repo_map_rust_modules._rust_capture_pattern("MAX")
    text = unit * (1_000_000 // len(unit))
    started = time.perf_counter()

    assert pattern.search(text) is None
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    "source",
    [
        '#[error("bad {}", port())]\nstruct Failed;\n',
        '#[display("{}", port())]\nstruct Failed;\n',
        "struct S {\n    #[builder(default(port()))]\n    p: u16,\n}\n",
        "fn t(#[values(port())] x: u16) {}\n",
        "fn t(#[with(port())] x: u16) {}\n",
        '#[cfg_attr(unix, error("{}", port()))]\nstruct Failed;\n',
    ],
    ids=["error", "display", "nested-default", "values", "with", "nested-error"],
)
def test_call_passed_directly_to_an_attribute_is_a_caller(tmp_path, source):
    _write(tmp_path, "a.rs", "pub fn port() -> u16 { 1 }\n")
    _write(tmp_path, "b.rs", source)
    line = next(i for i, text in enumerate(source.split("\n"), 1) if "port()" in text)

    assert _callers(tmp_path, "port") == [("b.rs", line)]


@pytest.mark.parametrize(
    "attribute",
    [
        'serde(default = "port")',
        'doc = "port()"',
        "arg(long, port)",
        "cfg_attr(unix, derive(port))",
        "builder(port(1))",
        'thiserror(port("x"))',
    ],
)
def test_other_attribute_words_are_not_calls(tmp_path, attribute):
    _write(tmp_path, "a.rs", "pub fn port() -> u16 { 1 }\n")
    _write(tmp_path, "b.rs", f"#[{attribute}]\nstruct S;\n")

    assert _callers(tmp_path, "port") == []


@pytest.mark.parametrize("call", ["item_id();", ""], ids=["called", "unused"])
def test_a_function_is_not_captured_by_a_route_string(tmp_path, call):
    _write(
        tmp_path,
        "lib.rs",
        f'fn item_id() {{}}\nfn t() {{ {call} route("/users/{{item_id}}"); }}\n',
    )

    plan, messages = _plan(tmp_path, "item_id")

    assert plan is not None
    assert messages == []


@pytest.mark.parametrize("keyword", ["const", "static"])
def test_a_captured_constant_is_still_not_renamed(tmp_path, keyword):
    source = f'{keyword} ITEM: u8 = 1;\nfn t() {{ println!("{{ITEM}}"); }}\n'
    _write(tmp_path, "lib.rs", source)

    plan, _messages = _plan(tmp_path, "ITEM")

    assert plan is None
