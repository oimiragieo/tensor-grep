"""An answer that misses a file says so, and names the real cause."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import output_envelope, sql_query
from tensor_grep.cli.main import app

runner = CliRunner()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "lib.py").write_text(
        "def pay(x: int) -> int:\n    return x\n\n\nclass Shop:\n    pass\n", encoding="utf-8"
    )
    return tmp_path


def _sql(project: Path, query: str) -> tuple[int, dict[str, Any]]:
    result = runner.invoke(app, ["sql", str(project), query, "--json"])
    return result.exit_code, json.loads(result.stdout)


def test_a_file_with_a_syntax_error_makes_the_symbols_table_incomplete(project: Path) -> None:
    (project / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    code, payload = _sql(project, "SELECT count(*) AS n FROM symbols")
    assert code == 2
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason"] == ["symbols_missing_files"]
    assert payload["resolution_gaps"][0]["files_sample"] == ["bad.py"]


def test_an_oversized_file_makes_the_symbols_table_incomplete(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "big.py").write_text("def big():\n    pass\n" + "# x\n" * 200, encoding="utf-8")
    monkeypatch.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "300")
    code, payload = _sql(project, "SELECT symbol FROM symbols")
    assert code == 2
    assert payload["resolution_gaps"][0]["files_sample"] == ["big.py"]


def test_the_text_output_names_the_file(project: Path) -> None:
    (project / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    result = runner.invoke(app, ["sql", str(project), "SELECT symbol FROM symbols"])
    assert result.exit_code == 2
    assert "INCOMPLETE RESULT" in result.stdout
    assert "bad.py" in result.stdout.splitlines()[0]


def test_files_that_parse_leave_the_symbols_table_complete(project: Path) -> None:
    (project / "notes.py").write_bytes("# caf\u00e9\ndef note():\n    pass\n".encode("latin-1"))
    (project / "readme.rb").write_text("def ruby; end\n", encoding="utf-8")
    code, payload = _sql(project, "SELECT symbol FROM symbols")
    assert code == 0
    assert payload["result_incomplete"] is False
    assert "resolution_gaps" not in payload


def test_the_signature_column_holds_the_defining_line(project: Path) -> None:
    code, payload = _sql(project, "SELECT symbol, signature FROM symbols ORDER BY line")
    assert code == 0
    assert payload["rows"] == [
        {"symbol": "pay", "signature": "def pay(x: int) -> int:"},
        {"symbol": "Shop", "signature": "class Shop:"},
    ]


def test_a_query_without_signatures_reads_no_source(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(records: Any) -> Any:
        raise AssertionError("signatures were built although the query does not read them")

    monkeypatch.setattr(sql_query, "_with_signatures", refuse)
    assert _sql(project, "SELECT symbol, line FROM symbols")[0] == 0


def _unreadable_payload(**extra: Any) -> dict[str, Any]:
    gap = {
        "language": "python",
        "reason": "file(s) could not be read and were not indexed",
        "files_sample": ["locked.py"],
        "remediation": "fix the file permissions or exclude the file(s) from PATH",
        "affects_completeness": "when_empty",
    }
    return {"partial": True, "resolution_gaps": [gap], **extra}


def test_an_unreadable_file_is_not_blamed_on_the_deadline() -> None:
    warning = output_envelope._scan_truncation_warning(
        _unreadable_payload(partial_reason="source_coverage")
    )
    assert warning is not None
    assert "locked.py" in warning
    assert "permissions" in warning
    assert "--deadline" not in warning


def test_a_deadline_is_still_named() -> None:
    for payload in (_unreadable_payload(partial_reason="deadline"), {"partial": True}):
        warning = output_envelope._scan_truncation_warning(payload)
        assert warning is not None
        assert "--deadline" in warning
