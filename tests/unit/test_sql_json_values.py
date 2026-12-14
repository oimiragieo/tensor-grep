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


def _reject_constant(token: str) -> None:
    raise AssertionError(f"Non-RFC8259 JSON constant: {token!r}")


def _strict_json_loads(raw: str) -> dict[str, object]:
    return json.loads(raw, parse_constant=_reject_constant)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1e999 AS amount",
        "SELECT -1e999 AS amount",
    ],
    ids=["pos-inf", "neg-inf"],
)
def test_c3_f27_sql_json_rejects_nonfinite_floats_with_strict_json_error(
    tmp_path: Path, query: str
) -> None:
    result = CliRunner().invoke(app, ["sql", str(tmp_path), query, "--json"])

    assert result.exit_code == 1, result.output
    payload = _strict_json_loads(result.stdout)
    assert isinstance(payload["error"], str)
    assert "Non-finite" in payload["error"]
    assert "amount" in payload["error"]
    assert payload["rows"] == []
    assert payload["count"] == 0
    assert payload["truncated"] is False
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason"] == "query_error"


def test_c3_f27_sql_plain_text_rejects_nonfinite_without_traceback(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["sql", str(tmp_path), "SELECT 1e999 AS amount"])

    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Non-finite" in result.output
    assert "amount" in result.output
    assert "ValueError" not in result.output
    assert "Traceback" not in result.output


def test_c3_f27_sql_json_accepts_finite_floats_and_ignores_nonfinite_beyond_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import mcp_server

    finite = CliRunner().invoke(
        app,
        ["sql", str(tmp_path), "SELECT 1.5 AS pos, -0.25 AS neg, 0.0 AS zero", "--json"],
    )
    assert finite.exit_code == 0, finite.output
    finite_payload = _strict_json_loads(finite.stdout)
    assert finite_payload["rows"] == [{"pos": 1.5, "neg": -0.25, "zero": 0.0}]

    beyond_limit = CliRunner().invoke(
        app,
        [
            "sql",
            str(tmp_path),
            "SELECT 1.5 AS amount UNION ALL SELECT 1e999 AS amount",
            "--limit",
            "1",
            "--json",
        ],
    )
    assert beyond_limit.exit_code == 2, beyond_limit.output
    beyond_payload = _strict_json_loads(beyond_limit.stdout)
    assert beyond_payload["rows"] == [{"amount": 1.5}]
    assert beyond_payload["truncated"] is True

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    mcp_raw = mcp_server.tg_sql("SELECT 1e999 AS amount", str(tmp_path))
    assert "Infinity" not in mcp_raw
    mcp_payload = _strict_json_loads(mcp_raw)
    assert isinstance(mcp_payload["error"], dict)
    assert "Non-finite" in mcp_payload["error"]["message"]
    assert "amount" in mcp_payload["error"]["message"]
