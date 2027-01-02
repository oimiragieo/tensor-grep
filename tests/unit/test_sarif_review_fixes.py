"""Review findings on `tg scan --sarif`: no secret-derived values, full regions, valid URIs."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.cli import _ast_scan_paths
from tensor_grep.cli.main import _run_ast_scan_payload, app
from tensor_grep.cli.sarif import FINGERPRINT_KEY, scan_payload_to_sarif


def _scan(root: Path, pattern: str, **kwargs: Any) -> dict[str, Any]:
    rule = {
        "id": "tok",
        "engine": "regex",
        "pattern": pattern,
        "language": "python",
        "severity": "high",
        "message": "token",
    }
    config = {
        "config_path": "x",
        "root_dir": root,
        "rule_dirs": [],
        "test_dirs": [],
        "language": "python",
    }
    kwargs.setdefault("ruleset_name", "test-regex")
    payload = _run_ast_scan_payload(
        config,
        [rule],
        routing_reason="builtin-ruleset-scan",
        include_sarif_matches=True,
        **kwargs,
    )
    document = scan_payload_to_sarif(payload, tool_version="t", base_path=str(root))
    return document["runs"][0]


def _region(result: dict[str, Any]) -> dict[str, int]:
    return result["locations"][0]["physicalLocation"]["region"]


def _cli_sarif(*args: str) -> dict[str, Any]:
    result = CliRunner().invoke(app, ["scan", *args, "--sarif"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["runs"][0]


needs_ast_grep = pytest.mark.skipif(
    not AstGrepWrapperBackend().is_available(), reason="--ruleset needs the ast-grep CLI"
)


def test_a_custom_rule_report_does_not_depend_on_the_matched_text(tmp_path: Path) -> None:
    reports = []
    for secret in ("hunter2hunter2", "correcthorse42"):
        (tmp_path / "s.py").write_text(f'password = "{secret}"\n', encoding="utf-8")
        reports.append(_scan(tmp_path, 'password = "[^"]+"'))
    assert reports[0]["results"], "premise: the planted secret is found"
    assert reports[0] == reports[1]


@needs_ast_grep
def test_the_report_does_not_depend_on_the_secret_text(tmp_path: Path) -> None:
    reports = []
    for secret in ("hunter2hunter2", "correcthorse42"):
        (tmp_path / "s.py").write_text(f'password = "{secret}"\n', encoding="utf-8")
        reports.append(
            _cli_sarif(
                "--ruleset", "secrets-basic", "--language", "python", "--path", str(tmp_path)
            )
        )
    assert reports[0]["results"], "premise: the planted secret is found"
    assert reports[0] == reports[1]


def test_a_match_inserted_above_takes_over_the_earlier_id(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("TOKEN  # old\n", encoding="utf-8")
    (old,) = _scan(tmp_path, "TOKEN")["results"]
    (tmp_path / "a.py").write_text("TOKEN  # new\nTOKEN  # old\n", encoding="utf-8")
    first, second = _scan(tmp_path, "TOKEN")["results"]
    assert first["partialFingerprints"] == old["partialFingerprints"]
    assert second["partialFingerprints"] != old["partialFingerprints"]
    assert "primaryLocationLineHash" not in first["partialFingerprints"]
    assert FINGERPRINT_KEY in first["partialFingerprints"]


def test_a_file_name_that_is_not_utf8_still_reports() -> None:
    finding = {"rule_id": "r", "message": "m", "files": ["a\udcff.py"], "matches": 1}
    document = scan_payload_to_sarif({"findings": [finding]}, tool_version="t")
    uri = document["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"][
        "uri"
    ]
    assert uri.startswith("a%") and uri.endswith(".py") and uri.isascii()


@pytest.mark.skipif(sys.platform != "linux", reason="needs a byte file name")
def test_scanning_a_non_utf8_file_name(tmp_path: Path) -> None:
    (tmp_path / "a\udcff.py").write_text("TOKEN\n", encoding="utf-8")
    (result,) = _scan(tmp_path, "TOKEN")["results"]
    location = result["locations"][0]["physicalLocation"]
    assert location["artifactLocation"]["uri"] == "a%FF.py"


def test_columns_are_utf16_units_and_ignore_the_byte_order_mark(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b'\xef\xbb\xbfs = "\xf0\x9f\x98\x80"; TOKEN\r\n')
    run = _scan(tmp_path, "TOKEN")
    assert run["columnKind"] == "utf16CodeUnits"
    assert _region(run["results"][0]) == {
        "startLine": 1,
        "startColumn": 11,
        "endLine": 1,
        "endColumn": 16,
    }


def test_byte_offsets_become_a_region_that_can_span_lines(tmp_path: Path) -> None:
    data = '\ufeffs = "\U0001f600"; f(\n  1)\n'.encode()
    (tmp_path / "a.py").write_bytes(data)
    match = SimpleNamespace(start_byte=data.index(b"f("), end_byte=data.index(b"1)") + 2)
    (row,) = _ast_scan_paths.group_occurrences(
        [_ast_scan_paths.occurrence(str(tmp_path / "a.py"), 1, match)], sarif_root=tmp_path
    )
    assert row["sarif_matches"] == [{"startColumn": 11, "endLine": 2, "endColumn": 5}]


def test_offsets_that_do_not_fit_the_line_give_no_columns(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x\ny\n", encoding="utf-8")
    match = SimpleNamespace(start_byte=0, end_byte=1)
    (row,) = _ast_scan_paths.group_occurrences(
        [_ast_scan_paths.occurrence(str(tmp_path / "a.py"), 2, match)], sarif_root=tmp_path
    )
    assert row["sarif_matches"] == [{}]


def test_taint_results_have_a_full_region_and_honour_inline_ignores(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_python")
    call = "subprocess.run(input(), shell=True)"
    (tmp_path / "a.py").write_text(
        f"import subprocess\n{call}\n{call}  # tg-ignore: python-taint-subprocess-shell\n",
        encoding="utf-8",
    )
    run = _scan(tmp_path, "NOTHING", ruleset_name="subprocess-safe")
    first, second = run["results"]
    assert _region(first) == {
        "startLine": 2,
        "startColumn": 1,
        "endLine": 2,
        "endColumn": len(call) + 1,
    }
    assert "suppressions" not in first
    assert second["suppressions"] == [{"kind": "inSource"}]


@needs_ast_grep
def test_single_and_multiple_file_arguments_give_relative_uris(tmp_path: Path) -> None:
    for name in ("d/s.py", "e/t.py"):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_text('password = "hunter2hunter2"\n', encoding="utf-8")

    def uris(*names: str) -> list[str]:
        paths = [str(tmp_path / name) for name in names]
        run = _cli_sarif("--ruleset", "secrets-basic", "--language", "python", *paths)
        return sorted(
            result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
            for result in run["results"]
        )

    assert uris("d/s.py") == ["s.py"]
    assert uris("d/s.py", "e/t.py") == ["d/s.py", "e/t.py"]
