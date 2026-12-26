"""The position helpers must import and work when ``lsprotocol`` (the ``[ast]`` extra) is absent."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType, SimpleNamespace

import pytest

import tensor_grep.cli

_NAME = "tensor_grep.cli.lsp_position_helpers"


@pytest.fixture
def helpers(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setitem(sys.modules, "lsprotocol", None)
    monkeypatch.setitem(sys.modules, "lsprotocol.types", None)
    original = importlib.import_module(_NAME)
    monkeypatch.setattr(tensor_grep.cli, "lsp_position_helpers", original)
    monkeypatch.delitem(sys.modules, _NAME)
    with pytest.raises(ImportError):
        importlib.import_module("lsprotocol.types")
    return importlib.import_module(_NAME)


def test_split_lsp_lines(helpers: ModuleType) -> None:
    assert helpers.split_lsp_lines("a\r\nb\rc\nd\u2028e") == ["a", "b", "c", "d\u2028e"]


def test_provider_position_encoding(helpers: ModuleType) -> None:
    encoding = helpers.provider_position_encoding
    assert encoding(SimpleNamespace()) == "utf-16"
    assert encoding(SimpleNamespace(position_encoding=" UTF-8 ")) == "utf-8"
    assert encoding(SimpleNamespace(position_encoding="utf-7")) is None
    assert encoding(SimpleNamespace(capabilities={"positionEncoding": "utf-32"})) == "utf-32"


@pytest.mark.parametrize(("encoding", "column"), [("utf-16", 3), ("utf-8", 5), ("utf-32", 2)])
def test_codepoint_to_col(helpers: ModuleType, encoding: str, column: int) -> None:
    assert helpers.codepoint_to_col(encoding, "\U0001f600ab", 2) == column


def test_mask_strings_and_comments(helpers: ModuleType) -> None:
    line = 'x = "a" + y  // z'
    masked = helpers._mask_strings_and_comments(line)
    assert masked == "x =     + y      "
    assert len(masked) == len(line)


def test_find_definition_name_span(helpers: ModuleType) -> None:
    assert helpers.find_definition_name_span('"work"; def work():', "work") == (12, 16)
    assert helpers.find_definition_name_span("nothing here", "work") is None
