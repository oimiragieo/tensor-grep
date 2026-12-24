"""A Rust lifetime is not an opening quote: the LSP masker must keep the code after it."""

from __future__ import annotations

from pathlib import Path

import pytest
from lsprotocol.types import Location, Position, Range

from tensor_grep.cli import lsp_position_encoding, repo_map

_LINE = "fn f<'a>(x: Foo<'a>) {}"


@pytest.mark.parametrize("is_definition", [True, False])
def test_symbol_between_two_lifetimes_is_located(is_definition: bool) -> None:
    start = Position(line=0, character=0)
    fallback = Location(uri="file:///x/lib.rs", range=Range(start=start, end=start))
    _, span = lsp_position_encoding.resolve_symbol_location_and_span(
        {"name": "Foo"},
        fallback,
        text=_LINE,
        encoding="utf-16",
        is_definition=is_definition,
    )
    assert span == (12, 15)


def test_provider_column_skips_a_comment_decoy_after_lifetimes(tmp_path: Path) -> None:
    source = tmp_path / "lib.rs"
    source.write_text("/* Foo */ fn f<'a>(x: Foo<'a>) {}\n", encoding="utf-8")
    assert repo_map._symbol_character_in_file(source, 1, "Foo") == 22


@pytest.mark.parametrize("literal", ["'x'", "'\\''", "'\\n'", "'\\u{1F600}'", "'é'"])
def test_rust_char_literals_are_still_masked(literal: str) -> None:
    line = f"let c = {literal}; go();"
    masked = lsp_position_encoding._mask_lines_strings_and_comments([line], rust=True)[0]
    assert masked == "let c = " + " " * len(literal) + "; go();"


def test_other_languages_still_mask_single_quoted_strings() -> None:
    masked = lsp_position_encoding._mask_strings_and_comments("x = 'Foo bar'")
    assert masked.rstrip() == "x ="
