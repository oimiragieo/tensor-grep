"""Review findings on the Rust caller, reference and symbol-kind changes."""

import subprocess

import pytest

from tensor_grep.cli import diff_impact, lsp_rename_spans, orient_capsule, repo_map
from tensor_grep.cli.agent import edit_plan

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


@pytest.mark.parametrize(
    ("definition", "importer", "source"),
    [
        ("a.rs", "lib.rs", "pub mod a;\npub use crate::a::helper;\n"),
        ("a.rs", "lib.rs", "mod a;\nuse crate::a::helper as other;\n"),
        ("a.js", "b.js", '// helper\nexport { helper } from "./a";\n'),
        ("a.js", "b.js", '// helper\nimport { helper } from "./a";\n'),
        ("a.ts", "b.ts", '// helper\nimport { helper } from "./a";\n'),
    ],
)
def test_import_only_file_is_referenced_not_called(tmp_path, definition, importer, source):
    keyword = (
        "pub fn helper() {}\n" if definition.endswith(".rs") else "export function helper() {}\n"
    )
    _write(tmp_path, definition, keyword)
    _write(tmp_path, importer, source)

    assert _lines(_refs(tmp_path, "helper"), importer) == [2]
    assert _lines(_callers(tmp_path, "helper"), importer) == []


def _rename_plan(root, symbol):
    current = repo_map.build_repo_map(root)
    return lsp_rename_spans.build_native_rename_plan(
        workspace_root=root,
        current_repo_map=current,
        defs_payload=repo_map.build_symbol_defs_from_map(current, symbol),
        refs_payload=repo_map.build_symbol_refs_from_map(current, symbol),
        symbol=symbol,
        open_buffers={},
        new_name="renamed",
    )


@pytest.mark.parametrize(
    ("name", "source", "importer", "imported"),
    [
        ("a.rs", "pub fn helper() {}\n", "lib.rs", "pub use crate::a::helper;\n"),
        ("a.js", "export function helper() {}\n", "b.js", 'export { helper } from "./a";\n'),
    ],
)
def test_rename_is_refused_when_another_file_re_exports_the_name(
    tmp_path, name, source, importer, imported
):
    _write(tmp_path, name, source)
    assert _rename_plan(tmp_path, "helper") is not None

    _write(tmp_path, importer, imported)

    assert _rename_plan(tmp_path, "helper") is None


@pytest.mark.parametrize(
    "item",
    [
        'const MAX: usize = 1;\nfn f() { println!("{MAX}"); }\n',
        "static MAX: usize = 1;\nfn f() -> usize { MAX }\n",
        "const MAX: usize = 1;\n",
        "mod MAX {}\n",
        "type MAX = u8;\nfn f(x: MAX) {}\n",
        "macro_rules! MAX { () => {} }\n",
    ],
)
def test_new_rust_symbol_kinds_are_not_renamed(tmp_path, item):
    _write(tmp_path, "lib.rs", item)

    assert _rename_plan(tmp_path, "MAX") is None


def test_type_alias_uses_are_all_references(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "pub type Id = u64;\nfn a(x: Id) {}\nfn b() -> Id { 0 }\nfn c() { Id::from(0u8); }\n",
    )

    assert _lines(_refs(tmp_path, "Id")) == [2, 3, 4]


def test_struct_uses_in_signatures_are_references_not_definitions(tmp_path):
    _write(tmp_path, "lib.rs", "struct Foo;\nfn a() -> Foo { Foo }\nimpl Foo {}\n")

    assert _lines(_refs(tmp_path, "Foo")) == [2, 3]


def _git(root, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _diff_after(root, files, old, new):
    for name, source in files.items():
        _write(root, name, source)
    _git(root, "init", "-q")
    _git(root, "add", "--", *files)
    _git(root, "commit", "-qm", "i")
    first = next(iter(files))
    _write(root, first, files[first].replace(old, new))
    return diff_impact.build_diff_blast_radius(root=root)


@pytest.mark.parametrize("keyword", ["const", "static"])
def test_changed_rust_constant_counts_its_users(tmp_path, keyword):
    files = {"src/lib.rs": f"pub {keyword} LIMIT: usize = 1;\n"}
    for i in range(12):
        files[f"src/u{i}.rs"] = f"use crate::LIMIT;\npub fn run{i}() -> usize {{ LIMIT }}\n"

    payload = _diff_after(tmp_path, files, "= 1", "= 2")

    assert [s["kind"] for s in payload["changed_symbols"]] == ["constant"]
    assert len(payload["callers"]) >= 12
    assert payload["risk_tier"] == "high"  # 13 files: `high` from 10, `critical` from 25


def test_diff_impact_counts_a_constant_used_only_in_a_format_string(tmp_path):
    files = {
        "src/lib.rs": "pub const LIMIT: usize = 1;\n",
        "src/user.rs": 'pub fn show() {\n    println!("{LIMIT}");\n}\n',
    }

    payload = _diff_after(tmp_path, files, "= 1", "= 2")

    assert [caller["file"].replace("\\", "/") for caller in payload["callers"]] == ["src/user.rs"]


def test_changed_module_is_not_a_changed_symbol(tmp_path):
    files = {"lib.rs": "fn f() {}\n#[cfg(test)]\nmod tests {\n    fn t() { let _ = 1; }\n}\n"}

    payload = _diff_after(tmp_path, files, "= 1", "= 2")

    assert [s["name"] for s in payload["changed_symbols"]] == ["t"]


def test_local_constant_is_not_a_symbol(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "fn f() {\n    const STEP: u8 = 1;\n}\nstruct S;\nimpl S { const WIDTH: u8 = 2; }\n",
    )

    assert repo_map.build_symbol_defs("STEP", tmp_path)["definitions"] == []
    assert repo_map.build_symbol_defs("WIDTH", tmp_path)["definitions"]


def test_orient_ranks_functions_before_constants_and_modules(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "".join(f"pub const C{i}: u8 = 0;\nmod m{i};\n" for i in range(8))
        + "pub fn work() {}\npub struct Thing;\n",
    )

    repo = repo_map.build_repo_map(tmp_path)
    (central,) = orient_capsule._central_files_from_map(repo, max_central_files=1)

    assert {s["kind"] for s in central["symbols"][:2]} == {"function", "struct"}
    assert central["score"] == 2.0


def test_mod_declaration_is_not_the_edit_target(tmp_path):
    _write(tmp_path, "lib.rs", "pub mod retry;\npub fn run() {}\n")
    _write(tmp_path, "retry.rs", "pub fn backoff_delay() -> u64 { 1 }\n")

    symbols = repo_map.build_context_pack("fix retry", tmp_path)["symbols"]
    assert "module" not in [s["kind"] for s in symbols]
    plan = repo_map.build_context_edit_plan("fix retry", tmp_path)["edit_plan_seed"]
    assert (plan.get("primary_symbol") or {}).get("kind") != "module"


def test_functions_rank_before_constants_for_the_same_match(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "pub const DELAY_SECONDS_MAX: u8 = 3;\npub fn apply_delay() {}\n",
    )

    symbols = repo_map.build_context_pack("update delay seconds handling", tmp_path)["symbols"]

    assert next(s["kind"] for s in symbols) == "function"


def test_macro_rows_are_labelled_when_a_function_shares_the_name(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        "macro_rules! log { () => {} }\nfn log() {}\nfn t() {\n log();\n log!();\n}\n",
    )

    for rows in (_callers(tmp_path, "log"), _refs(tmp_path, "log")):
        labels = {row["line"]: row.get("macro_invocation", False) for row in rows}
        assert labels[4] is False
        assert labels[5] is True


def test_type_only_file_keeps_its_import_line(tmp_path):
    _write(tmp_path, "a.rs", "pub struct Foo;\n")
    _write(tmp_path, "lib.rs", "mod a;\nuse crate::a::Foo;\nfn f(x: Foo) {}\n")

    assert _lines(_refs(tmp_path, "Foo"), "lib.rs") == [2, 3]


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


def test_a_named_mod_declaration_is_still_not_the_edit_target(tmp_path):
    _write(tmp_path, "lib.rs", "pub mod retry_policy;\npub fn run() {}\n")
    _write(tmp_path, "retry_policy.rs", "pub fn backoff() -> u64 { 1 }\n")

    current = repo_map.build_repo_map(tmp_path)
    picked = edit_plan._exact_query_match_primary_symbol(
        [], repo_map=current, query="fix retry_policy"
    )

    assert picked is None


@pytest.mark.parametrize(
    "attribute",
    ['default = "port"', 'rename = "p", default = "port"', 'serialize_with = "crate::a::port"'],
)
def test_serde_path_string_is_a_reference_and_blocks_rename(tmp_path, attribute):
    _write(
        tmp_path,
        "lib.rs",
        f"fn port() -> u16 {{ 1 }}\nstruct S {{\n    #[serde({attribute})]\n    p: u16,\n}}\n",
    )

    assert _lines(_refs(tmp_path, "port")) == [3]
    assert _callers(tmp_path, "port") == []
    assert _rename_plan(tmp_path, "port") is None


def test_serde_rename_string_is_not_a_reference(tmp_path):
    _write(
        tmp_path,
        "lib.rs",
        'fn port() {}\nstruct S {\n    #[serde(rename = "port")]\n    p: u16,\n}\n',
    )

    assert _refs(tmp_path, "port") == []
