"""A JS/TS `const` bound to a function, or a `function*`, is a definition."""

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map

_SOURCE = """\
{x}const pay = (x) => x + 1
{x}const fx = function (x) {{ return x }}
{x}const multi = (
  a,
  b,
) =>
  a + b
{x}const memo = React.memo((p) => {{
  return null
}})
{x}const fwd = forwardRef((p, ref) => null)
{x}function* gen() {{ yield 1 }}
{x}const NUM = 5
{x}const made = build((x) => x)
"""
_TYPED = """\
{x}const typed: Handler = async (x) => x
{x}const generic = <T,>(x: T): T => x
{x}const cast = ((x: number) => x) satisfies Handler
"""
_RANGES = {
    "pay": (1, 1),
    "fx": (2, 2),
    "multi": (3, 7),
    "memo": (8, 10),
    "fwd": (11, 11),
    "gen": (12, 12),
}


@pytest.mark.parametrize("export", ["export ", ""])
@pytest.mark.parametrize("suffix", [".js", ".jsx", ".ts", ".tsx"])
def test_function_valued_constants_are_definitions(
    tmp_path: Path, suffix: str, export: str
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")
    typed = suffix in {".ts", ".tsx"}
    text = (_SOURCE + (_TYPED if typed else "")).format(x=export)
    (tmp_path / "a").with_suffix(suffix).write_text(text, encoding="utf-8", newline="\n")
    lines = text.split("\n")
    expected = dict(_RANGES)
    if typed:
        expected.update(typed=(15, 15), generic=(16, 16), cast=(17, 17))

    for name, (start, end) in expected.items():
        defs = repo_map.build_symbol_defs(name, tmp_path)["definitions"]
        assert [(d["line"], d["end_line"]) for d in defs] == [(start, end)], name
        sources = repo_map.build_symbol_source(name, tmp_path)["sources"]
        assert [(s["start_line"], s["end_line"]) for s in sources] == [(start, end)], name
        block = "\n".join(lines[start - 1 : end]) + "\n"
        # The parser's block starts at the declaration itself, without `export`.
        assert sources[0]["source"] == block.removeprefix(export), name
    for name in ("NUM", "made"):
        assert repo_map.build_symbol_defs(name, tmp_path)["definitions"] == [], name


def test_exported_arrow_is_found_without_a_grammar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for parser in ("_javascript_parser", "_typescript_parser"):
        monkeypatch.setattr(repo_map, parser, lambda *args, **kwargs: None)
    (tmp_path / "a.ts").write_text(
        "export const pay = (x: number) => x\n"
        "export const typed: Handler = async x => x\n"
        "export function* gen() { yield 1 }\n",
        encoding="utf-8",
        newline="\n",
    )
    for name in ("pay", "typed", "gen"):
        _, symbols = repo_map._regex_imports_and_symbols(tmp_path / "a.ts")
        assert [s["name"] for s in symbols].count(name) == 1, name
        assert len(repo_map._regex_symbol_sources(tmp_path / "a.ts", name)) == 1, name
