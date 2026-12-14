from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app


@pytest.mark.parametrize(
    "query, rows",
    [
        ("SELECT x'41' AS payload", [{"payload": "b'A'"}]),
        (
            "SELECT 7 AS answer, 'ok' AS label, NULL AS absent",
            [{"answer": 7, "label": "ok", "absent": None}],
        ),
        ("SELECT 1 AS answer WHERE 0", []),
    ],
    ids=["blob", "scalar-string-null", "empty"],
)
def test_sql_json_values(tmp_path: Path, query: str, rows: list[dict[str, object]]) -> None:
    result = CliRunner().invoke(app, ["sql", str(tmp_path), query, "--json"])

    assert result.exit_code == 0, repr(result.exception)
    payload = json.loads(result.stdout)
    assert payload["rows"] == rows
    assert payload["count"] == len(rows)
    assert payload["truncated"] is False
    assert payload["result_incomplete"] is False
    assert payload["partial"] is False


def test_sql_blob_text_control(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["sql", str(tmp_path), "SELECT x'41' AS payload"])

    assert result.exit_code == 0, repr(result.exception)
    assert "b'A'" in result.stdout
    assert "(1 row)" in result.stdout


@pytest.mark.parametrize(
    "query, error",
    [
        ("SELECT FROM", "syntax error"),
        ("SELECT x'41' AS payload, 1 AS payload", "duplicate column"),
    ],
    ids=["syntax", "duplicate-column"],
)
def test_sql_json_error_controls(tmp_path: Path, query: str, error: str) -> None:
    result = CliRunner().invoke(app, ["sql", str(tmp_path), query, "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert error in payload["error"]
    assert payload["rows"] == []
    assert payload["count"] == 0
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason"] == "query_error"


def test_c3_f18_sql_javascript_filter_includes_js_jsx_mjs_cjs_without_explicit_language(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.js").write_text("export function fnJs() { return 1; }\n", encoding="utf-8")
    (tmp_path / "b.jsx").write_text("export function fnJsx() { return 2; }\n", encoding="utf-8")
    (tmp_path / "c.mjs").write_text("export function fnMjs() { return 3; }\n", encoding="utf-8")
    (tmp_path / "d.cjs").write_text(
        "function fnCjs() { return 4; }\nmodule.exports = { fnCjs };\n", encoding="utf-8"
    )

    result = CliRunner().invoke(
        app,
        [
            "sql",
            str(tmp_path),
            "SELECT symbol, language FROM symbols WHERE language = 'javascript' ORDER BY symbol",
            "--json",
        ],
    )

    assert result.exit_code == 0, repr(result.exception)
    payload = json.loads(result.stdout)
    assert payload["rows"] == [
        {"symbol": "fnCjs", "language": "javascript"},
        {"symbol": "fnJs", "language": "javascript"},
        {"symbol": "fnJsx", "language": "javascript"},
        {"symbol": "fnMjs", "language": "javascript"},
    ]


def test_c3_f18_sql_preserves_header_h_as_c_and_explicit_language_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import repo_map

    def _fake_build_repo_map(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "files": [],
            "partial": False,
            "result_incomplete": False,
            "symbols": [
                {
                    "name": "headerSym",
                    "kind": "function",
                    "file": str(tmp_path / "header.h"),
                    "line": 1,
                },
                {
                    "name": "upperMjsSym",
                    "kind": "function",
                    "file": str(tmp_path / "upper.MJS"),
                    "line": 1,
                },
                {
                    "name": "unknownSym",
                    "kind": "function",
                    "file": str(tmp_path / "unknown.rb"),
                    "line": 1,
                },
                {
                    "name": "overrideSym",
                    "kind": "function",
                    "file": str(tmp_path / "c.mjs"),
                    "line": 1,
                    "language": "custom-js",
                },
            ],
        }

    monkeypatch.setattr(repo_map, "build_repo_map", _fake_build_repo_map)

    result = CliRunner().invoke(
        app,
        [
            "sql",
            str(tmp_path),
            "SELECT symbol, language FROM symbols ORDER BY symbol",
            "--json",
        ],
    )

    assert result.exit_code == 0, repr(result.exception)
    payload = json.loads(result.stdout)
    assert payload["rows"] == [
        {"symbol": "headerSym", "language": "c"},
        {"symbol": "overrideSym", "language": "custom-js"},
        {"symbol": "unknownSym", "language": "rb"},
        {"symbol": "upperMjsSym", "language": "javascript"},
    ]
