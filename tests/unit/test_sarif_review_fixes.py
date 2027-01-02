"""Review findings on `tg scan --sarif`: no secret-derived values, full regions, valid URIs."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.cli import _ast_scan_paths, ast_taint
from tensor_grep.cli.ast_scan import _occurrence_has_inline_suppression
from tensor_grep.cli.main import _run_ast_scan_payload, app
from tensor_grep.cli.sarif import FINGERPRINT_KEY, scan_payload_to_sarif

TAINTED_CALL = "subprocess.run(input(), shell=True)"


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
    call = TAINTED_CALL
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


class _CountingText(str):
    """A line that records how many characters are copied out of it."""

    copied = 0

    def __getitem__(self, key: Any) -> str:
        part = str.__getitem__(self, key)
        _CountingText.copied += len(part)
        return part


class _CountingBytes(bytes):
    """File content that records how many bytes are copied or scanned."""

    touched = 0

    def __getitem__(self, key: Any) -> Any:
        part = bytes.__getitem__(self, key)
        _CountingBytes.touched += len(part) if isinstance(part, bytes) else 1
        return part

    def count(self, *args: Any) -> int:
        _CountingBytes.touched += len(bytes.__getitem__(self, slice(*args[1:3])))
        return bytes.count(self, *args)

    def find(self, *args: Any) -> int:
        found = bytes.find(self, *args)
        _CountingBytes.touched += (len(self) if found < 0 else found) - (args[1:2] or (0,))[0]
        return found


def test_columns_of_many_matches_on_one_line_cost_the_line_once() -> None:
    line = _CountingText("\u00e9 TOKEN " * 500)
    _CountingText.copied = 0
    found = list(re.finditer("TOKEN", line))
    rows = _ast_scan_paths.regex_occurrences("a.py", 1, line, found)
    assert [row["region"]["startColumn"] for row in rows[:2]] == [3, 11]
    assert _CountingText.copied <= len(line)


def test_columns_of_many_ast_matches_cost_the_file_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _CountingBytes("\u00e9 = f()\n".encode() * 500)
    monkeypatch.setattr(Path, "read_bytes", lambda self: data)
    _CountingBytes.touched = 0
    size = len(data) // 500
    matches = [
        _ast_scan_paths.occurrence(
            "a.py", n + 1, SimpleNamespace(start_byte=n * size + 5, end_byte=n * size + 8)
        )
        for n in range(500)
    ]
    rows = _ast_scan_paths.group_occurrences(matches, sarif_root=tmp_path)
    assert rows[-1]["sarif_matches"] == [{"startColumn": 5, "endLine": 500, "endColumn": 8}]
    assert _CountingBytes.touched <= 3 * len(data)


def _regex_rule_file(tmp_path: Path) -> str:
    rule = tmp_path / "rule.yml"
    rule.write_text(
        "id: tok\nlanguage: python\nengine: regex\nrule:\n  pattern: TOKEN\n", encoding="utf-8"
    )
    return str(rule)


@pytest.mark.parametrize("mode", [[], ["--json"], ["--sarif"]])
@pytest.mark.parametrize("option", ["--baseline", "--suppressions"])
def test_taint_results_say_when_baseline_and_suppressions_do_not_cover_them(
    tmp_path: Path, mode: list[str], option: str
) -> None:
    pytest.importorskip("tree_sitter_python")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "import subprocess  # TOKEN\nsubprocess.run(input(), shell=True)\n", encoding="utf-8"
    )
    scan = ["scan", "-r", _regex_rule_file(tmp_path), "--path", str(tmp_path / "src"), *mode]
    saved = tmp_path / "saved.json"
    writer = option.replace("--", "--write-")
    extra = ["--justification", "fixture"] if option == "--suppressions" else []
    written = CliRunner().invoke(app, [*scan, writer, str(saved), *extra])
    assert written.exit_code == 0, written.output
    assert "taint" not in written.stderr

    result = CliRunner().invoke(app, [*scan, option, str(saved)])

    assert result.exit_code == 0, result.output
    assert [line for line in result.stderr.splitlines() if "taint" in line] == [
        "warning: --suppressions and --baseline do not cover taint results."
    ]
    assert "do not cover" not in result.stdout


def test_folder_and_outside_file_give_relative_uris_in_both_orders(tmp_path: Path) -> None:
    for name in ("d/a.py", "e/f.py"):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_text("TOKEN\n", encoding="utf-8")
    rule = _regex_rule_file(tmp_path)
    for order in (("d", "e/f.py"), ("e/f.py", "d")):
        run = _cli_sarif("-r", rule, *(str(tmp_path / name) for name in order))
        assert sorted(
            result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
            for result in run["results"]
        ) == ["d/a.py", "e/f.py"], order


def _link_folder(target: Path, link: Path) -> None:
    """A junction on Windows (needs no privilege), a symlink elsewhere."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_folders_below_a_link_give_uris_relative_to_their_common_folder(tmp_path: Path) -> None:
    repo = tmp_path / "far" / "away" / "repo"
    for name in ("src/a.py", "tests/t.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("TOKEN\n", encoding="utf-8")
    (tmp_path / "links").mkdir()
    link = tmp_path / "links" / "repo"
    _link_folder(repo, link)
    rule = _regex_rule_file(tmp_path)
    for order in (("src", "tests"), ("tests", "src")):
        run = _cli_sarif("-r", rule, *(str(link / name) for name in order))
        assert sorted(
            result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
            for result in run["results"]
        ) == ["src/a.py", "tests/t.py"], order


def test_a_taint_file_replaced_after_the_scan_is_not_read_again(tmp_path: Path) -> None:
    secret = "\u00e9 outside = 1  # tg-ignore: rule\n"
    (tmp_path / "a.py").write_text(secret, encoding="utf-8")
    flow = SimpleNamespace(
        file="a.py", sink_line=1, sink_span=(3, 10), rule_id="rule", language="python"
    )

    def refused(path: str) -> bytes:
        raise ValueError(f"Refusing symlink or reparse point: {path}")

    for read, region, status in (
        (refused, {}, "new"),
        (
            lambda path: (tmp_path / path).read_bytes(),
            {"startColumn": 3, "endLine": 1, "endColumn": 10},
            "inline-suppressed",
        ),
    ):
        rows: list[dict[str, object]] = [{}]
        _ast_scan_paths.annotate_taint(
            rows, [flow], tmp_path, _occurrence_has_inline_suppression, read
        )
        assert rows == [{"sarif_region": region, "sarif_status": status}]


def test_taint_regions_use_the_confined_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("tree_sitter_python")
    source = tmp_path / "a.py"
    source.write_text(f"import subprocess\n{TAINTED_CALL}\n", encoding="utf-8")
    read, scan = ast_taint._validate_confined_file, ast_taint.scan_files_taint
    calls: list[str] = []

    def scan_then_grow(*args: Any, **kwargs: Any) -> Any:
        result = scan(*args, **kwargs)
        assert result.flows
        with source.open("ab") as handle:
            handle.write(b"#" * ast_taint.MAX_TAINT_FILE_BYTES)
        calls.clear()
        return result

    def recorded(path: Any, **kwargs: Any) -> Any:
        calls.append(str(path))
        return read(path, **kwargs)

    monkeypatch.setattr(ast_taint, "scan_files_taint", scan_then_grow)
    monkeypatch.setattr(ast_taint, "_validate_confined_file", recorded)
    (found,) = _scan(tmp_path, "NOTHING", ruleset_name="subprocess-safe")["results"]
    assert len(calls) == 1
    assert _region(found) == {"startLine": 2}


def test_an_empty_match_before_a_match_at_the_same_column_keeps_both() -> None:
    matches = list(re.finditer("(?=TOKEN)|TOKEN", "TOKEN"))
    rows = _ast_scan_paths.regex_occurrences("a.py", 1, "TOKEN", matches)
    grouped = _ast_scan_paths.group_occurrences(rows, sarif_root=Path("."))
    assert [match["endColumn"] for match in grouped[0]["sarif_matches"]] == [1, 6]


def test_regex_matches_keep_one_entry_per_line_without_sarif() -> None:
    line = "TOKEN " * 50
    matches = list(re.finditer("TOKEN", line))
    assert len(_ast_scan_paths.regex_occurrences("a.py", 1, line, matches, False)) == 1
