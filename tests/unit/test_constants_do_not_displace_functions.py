"""A file full of constants still shows its functions and classes first."""

from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import codemap, repo_map

_SOURCE = (
    "".join(f"LIMIT_{i} = {i}\n" for i in range(60))
    + "\n\ndef retry_request():\n    return wait()\n"
    + "\n\nclass RetryPolicy:\n    pass\n"
    + "\n\ndef wait():\n    return LIMIT_0\n"
)
_BUILDERS = {
    "context_render": lambda root: repo_map.build_context_render("retry request", root),
    "edit_plan": lambda root: repo_map.build_context_edit_plan("retry request", root),
    "blast_radius_render": lambda root: repo_map.build_symbol_blast_radius_render(
        "retry_request", root
    ),
    "blast_radius_plan": lambda root: repo_map.build_symbol_blast_radius_plan(
        "retry_request", root
    ),
}


def _symbol_lists(value: Any):
    """Every list of symbol records anywhere in a payload."""
    if isinstance(value, dict):
        for item in value.values():
            yield from _symbol_lists(item)
    elif isinstance(value, list):
        if value and all(isinstance(item, dict) and "kind" in item for item in value):
            yield [item for item in value if "name" in item]
        for item in value:
            yield from _symbol_lists(item)


@pytest.mark.parametrize("command", sorted(_BUILDERS))
def test_functions_come_before_constants(tmp_path: Path, command: str) -> None:
    (tmp_path / "retry.py").write_text(_SOURCE, encoding="utf-8")

    payload = _BUILDERS[command](tmp_path)

    for found in _symbol_lists(payload):
        kinds = [item.get("kind") == "constant" for item in found]
        assert kinds == sorted(kinds), [item["name"] for item in found][:8]
    for summary in payload.get("file_summaries", []):
        assert "retry_request" in [item["name"] for item in summary["symbols"]]


def test_file_summaries_put_functions_first(tmp_path: Path) -> None:
    (tmp_path / "retry.py").write_text(_SOURCE, encoding="utf-8")
    rm = repo_map.build_repo_map(tmp_path)

    names = [
        s["name"]
        for s in repo_map._file_summaries(rm["symbols"], [rm["symbols"][0]["file"]])[0]["symbols"]
    ]

    assert names[:3] == ["retry_request", "RetryPolicy", "wait"]


def test_codemap_cut_keeps_the_functions(tmp_path: Path) -> None:
    (tmp_path / "retry.py").write_text(_SOURCE, encoding="utf-8")
    out = tmp_path / "map"

    codemap.build_codemap(tmp_path, out=out)

    text = "\n".join(page.read_text(encoding="utf-8") for page in out.rglob("*.md"))
    assert all(name in text for name in ("retry_request", "RetryPolicy", "wait"))
