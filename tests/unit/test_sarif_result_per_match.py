"""One SARIF result per match, with file and line (audit S2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tensor_grep.cli.main import _run_ast_scan_payload
from tensor_grep.cli.sarif import FINGERPRINT_KEY, scan_payload_to_sarif

_RULE: dict[str, Any] = {
    "id": "tok",
    "engine": "regex",
    "pattern": "TOKEN",
    "language": "python",
    "severity": "high",
    "message": "token",
}


def _scan(root: Path, **kwargs: Any) -> dict[str, Any]:
    return _run_ast_scan_payload(
        {
            "config_path": "x",
            "root_dir": root,
            "rule_dirs": [],
            "test_dirs": [],
            "language": "python",
        },
        [dict(_RULE)],
        routing_reason="builtin-ruleset-scan",
        ruleset_name="test-regex",
        **kwargs,
    )


def _results(root: Path, **kwargs: Any) -> list[dict[str, Any]]:
    payload = _scan(root, include_sarif_matches=True, **kwargs)
    document = scan_payload_to_sarif(payload, tool_version="t", base_path=str(root))
    return document["runs"][0]["results"]


def _where(result: dict[str, Any]) -> tuple[str, int, int]:
    (location,) = result["locations"]
    physical = location["physicalLocation"]
    region = physical["region"]
    return physical["artifactLocation"]["uri"], region["startLine"], region["startColumn"]


def _tree(root: Path) -> None:
    (root / "a b.py").write_text("TOKEN = TOKEN\nx = 1\nTOKEN\n", encoding="utf-8")
    (root / "c.py").write_text("y = TOKEN\n", encoding="utf-8")


def test_each_match_is_its_own_result_with_a_region(tmp_path: Path) -> None:
    _tree(tmp_path)
    results = _results(tmp_path)
    assert [_where(r) for r in results] == [
        ("a%20b.py", 1, 1),
        ("a%20b.py", 1, 9),
        ("a%20b.py", 3, 1),
        ("c.py", 1, 5),
    ]
    assert len({r["partialFingerprints"][FINGERPRINT_KEY] for r in results}) == 4


def test_fingerprints_survive_lines_moving_and_files_being_added(tmp_path: Path) -> None:
    _tree(tmp_path)
    before = {r["partialFingerprints"][FINGERPRINT_KEY] for r in _results(tmp_path)}
    (tmp_path / "c.py").write_text("\n\ny = TOKEN\n", encoding="utf-8")
    (tmp_path / "d.py").write_text("TOKEN\n", encoding="utf-8")
    after = {r["partialFingerprints"][FINGERPRINT_KEY] for r in _results(tmp_path)}
    assert before < after and len(after) == 5


def test_suppression_and_baseline_apply_per_result(tmp_path: Path) -> None:
    _tree(tmp_path)
    (tmp_path / "c.py").write_text("y = TOKEN  # tg-ignore: tok\n", encoding="utf-8")
    suppressions = tmp_path / "s.json"
    suppressions.write_text(
        json.dumps({
            "entries": [
                {
                    "fingerprint": _scan(tmp_path)["findings"][0]["fingerprint"],
                    "file": str(tmp_path / "a b.py"),
                    "line": 3,
                    "justification": "fixture",
                    "created_at": "2027-01-01T00:00:00Z",
                }
            ]
        }),
        encoding="utf-8",
    )
    results = _results(tmp_path, suppressions_path=str(suppressions))
    assert [r.get("suppressions") for r in results] == [
        None,
        None,
        [{"kind": "external"}],
        [{"kind": "inSource"}],
    ]


def test_json_payload_is_unchanged_without_sarif(tmp_path: Path) -> None:
    _tree(tmp_path)
    finding = _scan(tmp_path)["findings"][0]
    assert "occurrences" not in finding and "_raw_occurrences" not in finding


def test_taint_findings_reach_sarif() -> None:
    document = scan_payload_to_sarif(
        {
            "findings": [],
            "taint_findings": [
                {
                    "rule_id": "python-taint-subprocess-shell",
                    "language": "python",
                    "severity": "high",
                    "message": "Tainted input reaches a shell.",
                    "file": "/repo/a.py",
                    "sink_line": 2,
                    "snippet": "subprocess.run(input(), shell=True)",
                }
            ],
        },
        tool_version="t",
        base_path="/repo",
    )
    run = document["runs"][0]
    (result,) = run["results"]
    assert result["locations"][0]["physicalLocation"] == {
        "artifactLocation": {"uri": "a.py"},
        "region": {"startLine": 2},
    }
    assert run["tool"]["driver"]["rules"][result["ruleIndex"]]["id"] == result["ruleId"]
    assert result["partialFingerprints"][FINGERPRINT_KEY]
