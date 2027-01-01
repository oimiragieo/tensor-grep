"""An answer that misses a file says so, and names the real cause."""

from __future__ import annotations

import dataclasses
import json
import math
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import lang_registry, output_envelope, sql_query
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
    assert payload["resolution_gaps"][0]["files_sample"] == ["notes.py"]  # named, not blocking


@pytest.mark.parametrize("table", ["SYMBOLS", '"Symbols"'])
def test_the_spelling_of_the_table_name_does_not_matter(project: Path, table: str) -> None:
    (project / "bad.py").write_text("import os\ndef broken(:\n", encoding="utf-8")
    assert _sql(project, f"SELECT count(*) AS n FROM {table}")[0] == 2


def test_an_uppercase_imports_table_is_filled(project: Path) -> None:
    (project / "a.py").write_text("import os\n", encoding="utf-8")
    assert _sql(project, "SELECT count(*) AS n FROM IMPORTS")[1]["rows"] == [{"n": 1}]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le"])
def test_a_utf16_file_is_named_apart_from_other_encodings(project: Path, encoding: str) -> None:
    for name in "abcdef":
        (project / f"{name}.ts").write_bytes("// caf\u00e9\n".encode("latin-1"))
    (project / "wide.ts").write_bytes("export function wide() {}\n".encode(encoding))
    code, payload = _sql(project, "SELECT symbol FROM symbols")
    assert code == 2
    assert ["wide.ts"] in [gap["files_sample"] for gap in payload["resolution_gaps"]]


def test_a_utf16_file_with_few_ascii_characters_is_recognised(project: Path) -> None:
    source = "// " + "\u6f22" * 100 + "\nfunction wide() {}\n"
    (project / "wide.ts").write_bytes(source.encode("utf-16"))
    assert _sql(project, "SELECT symbol FROM symbols")[0] == 2


def test_building_signatures_stops_at_the_scan_deadline(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = sql_query._signatures
    monkeypatch.setattr(sql_query, "_signatures", lambda records, _, hit: real(records, 0.0, hit))
    code, payload = _sql(project, "SELECT symbol, signature FROM symbols ORDER BY line")
    assert code == 2
    assert payload["incomplete_reason"] == ["symbols_deadline"]
    assert [row["signature"] for row in payload["rows"]] == [None, None]


def test_a_stray_nul_is_not_called_utf16(project: Path) -> None:
    source = "// caf\u00e9 \0\nfunction note() {}\n"
    (project / "n.js").write_bytes(source.encode("latin-1"))
    assert _sql(project, "SELECT symbol FROM symbols")[0] == 0


def test_a_language_without_its_parser_makes_the_symbols_table_incomplete(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "main.go").write_text("package main\nfunc Run() {}\n", encoding="utf-8")
    spec = lang_registry.spec_for_path(project / "main.go")
    assert spec is not None
    real = lang_registry.spec_for_path
    missing = dataclasses.replace(spec, parser_for_path=lambda path: None)
    monkeypatch.setattr(
        lang_registry, "spec_for_path", lambda p: missing if str(p).endswith(".go") else real(p)
    )
    code, payload = _sql(project, "SELECT symbol FROM symbols")
    assert code == 2
    assert payload["resolution_gaps"][0]["language"] == "go"


def test_a_single_file_path_names_the_file(project: Path) -> None:
    bad = project / "bad.py"
    bad.write_text("def broken(:\n", encoding="utf-8")
    assert _sql(bad, "SELECT symbol FROM symbols")[1]["resolution_gaps"][0]["files_sample"] == [
        "bad.py"
    ]


def test_a_query_that_cannot_be_probed_still_gets_signatures(project: Path) -> None:
    query = "SELECT signature FROM symbols WHERE symbol = 'pay'".ljust(9_996)
    assert _sql(project, query)[1]["rows"] == [{"signature": "def pay(x: int) -> int:"}]


def test_signatures_of_a_long_line_are_cut_once(tmp_path: Path) -> None:
    line = " " + "function f(){}" * 20_000 + " "
    (tmp_path / "min.js").write_text(line, encoding="utf-8")
    records = [(str(tmp_path / "min.js"), "f", "function", 1, 1, "javascript", None)] * 50_000
    start = time.perf_counter()
    assert set(sql_query._signatures(records, math.inf, SimpleNamespace(hit=False))) == {
        line.strip()[:200]
    }
    assert time.perf_counter() - start < 3  # copying the line for every symbol takes over 10 s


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
    def refuse(*_: Any) -> Any:
        raise AssertionError("signatures were built although the query does not read them")

    monkeypatch.setattr(sql_query, "_signatures", refuse)
    assert _sql(project, "SELECT symbol, line FROM symbols")[0] == 0


def _unreadable_payload(**extra: Any) -> dict[str, Any]:
    syntax = {
        "language": "python",
        "reason": "python file(s) had syntax errors or could not be read and were not indexed",
        "files_sample": ["typo.py"],
    }
    coverage = {"omitted_files": 1, "sample": [{"path": "locked.py", "reason": "refused"}]}
    return {
        "partial": True,
        "resolution_gaps": [syntax],
        "symbol_cache_coverage": coverage,
        **extra,
    }


def test_an_unreadable_file_is_not_blamed_on_the_deadline() -> None:
    warning = output_envelope._scan_truncation_warning(
        _unreadable_payload(deadline_limit={"deadline_exceeded": False})
    )
    assert warning is not None
    assert "locked.py" in warning
    assert "typo.py" not in warning
    assert "permissions" in warning
    assert "--deadline" not in warning


def test_a_file_over_the_parse_limit_names_that_limit() -> None:
    payload = _unreadable_payload()
    payload["symbol_cache_coverage"]["parse_cap_only"] = True
    assert "TENSOR_GREP_MAX_PARSE_BYTES" in str(output_envelope._scan_truncation_warning(payload))


def test_a_deadline_is_still_named() -> None:
    for payload in (
        _unreadable_payload(partial_reason="deadline"),
        _unreadable_payload(deadline_limit={"deadline_exceeded": True}),
        {"partial": True},
    ):
        warning = output_envelope._scan_truncation_warning(payload)
        assert warning is not None
        assert "--deadline" in warning


def test_a_file_dropped_at_the_deadline_is_not_a_permission_problem() -> None:
    payload = _unreadable_payload()
    payload["symbol_cache_coverage"]["sample"][0]["reason"] = "reconciliation deadline exceeded"
    assert "--deadline" in str(output_envelope._scan_truncation_warning(payload))


def test_the_warning_lists_few_files_and_only_those_of_its_cause() -> None:
    payload = _unreadable_payload(path="/p")
    payload["symbol_cache_coverage"]["sample"] = [
        {"path": "/p/big.py", "reason": "symbol cache file exceeds 9 bytes: /p/big.py"},
        *({"path": f"/p/f{n}.py", "reason": "refused"} for n in range(9)),
    ]
    warning = str(output_envelope._scan_truncation_warning(payload))
    assert "big.py" not in warning
    assert "f4.py" in warning
    assert "f5.py" not in warning


def test_files_left_out_of_a_complete_answer_give_no_warning():
    """`callers` with an answer stays complete even though one file was too large to parse."""
    from tensor_grep.cli.completeness_output import coverage_gap_banner

    omitted = {
        "omitted_files": 1,
        "parse_cap_only": True,
        "sample": [{"path": "big.py", "reason": "symbol cache file exceeds 1024 bytes: big.py"}],
    }
    assert coverage_gap_banner({"symbol_cache_coverage": omitted}) is None
    assert "big.py" in str(coverage_gap_banner({"symbol_cache_coverage": omitted, "partial": True}))
