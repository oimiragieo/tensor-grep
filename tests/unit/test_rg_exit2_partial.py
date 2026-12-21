"""PR-A slice 3 (rg-exit2-partial-results): rg exit 2 is a SOFT per-file error (e.g. one
unreadable/missing path among many) AND rg still emits matches for the readable files. The old
parser raised unconditionally on exit>1, discarding those partial results. Fix: parse-first, then
keep partial results + flag result_incomplete (rg-parity exit 2 + a suppression!=absence marker);
only a genuine total failure (exit>2, or exit 2 with nothing parsed) stays fail-closed.
"""

from __future__ import annotations

import json as _json
import subprocess
from types import SimpleNamespace

import pytest

import tensor_grep.backends.ripgrep_backend as rb
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import SearchResult, merge_runtime_routing


def _fake(returncode: int, stdout: str, stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _match(path: str = "a.log", text: str = "ERROR", line: int = 1) -> str:
    return _json.dumps({
        "type": "match",
        "data": {"path": {"text": path}, "lines": {"text": text + "\n"}, "line_number": line},
    })


def _patch_rg(monkeypatch, fake):
    monkeypatch.setattr(rb, "run_subprocess", lambda *a, **k: fake)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")


def test_search_exit2_with_matches_keeps_partial_and_flags_incomplete(monkeypatch) -> None:
    _patch_rg(monkeypatch, _fake(2, _match() + "\n", "rg: b.log: No such file or directory"))
    result = RipgrepBackend().search("a.log", "ERROR", SearchConfig())
    assert result.total_matches == 1  # partial results KEPT (was: discarded via raise)
    assert result.result_incomplete is True
    assert "No such file" in (result.incomplete_reason or "")
    # Task #276 slice 1: rg's own soft exit-2 error is always a per-path access problem -- a
    # machine-branchable class alongside the free-text reason.
    assert result.incomplete_reason_class == "unreadable_path"


def test_search_exit2_zero_parsed_still_fails_closed(monkeypatch) -> None:
    # exit 2 with NOTHING parsed = a genuine failure (e.g. regex syntax) -> raise, byte-identical.
    _patch_rg(monkeypatch, _fake(2, "", "regex parse error"))
    with pytest.raises(RuntimeError, match="exit code 2"):
        RipgrepBackend().search("a.log", "ERROR", SearchConfig())


def test_search_exit_gt2_always_fails_closed_even_with_matches(monkeypatch) -> None:
    _patch_rg(monkeypatch, _fake(3, _match() + "\n", "fatal"))
    with pytest.raises(RuntimeError, match="exit code 3"):
        RipgrepBackend().search("a.log", "ERROR", SearchConfig())


def test_search_exit01_unchanged(monkeypatch) -> None:
    _patch_rg(monkeypatch, _fake(0, _match() + "\n"))
    result = RipgrepBackend().search("a.log", "ERROR", SearchConfig())
    assert result.total_matches == 1
    assert result.result_incomplete is False
    assert result.incomplete_reason_class is None


def test_search_timeout_returns_incomplete_envelope_not_crash(monkeypatch) -> None:
    """review review of #400, finding H2: the aggregate JSON path had NO handler for a
    timed-out rg subprocess, so ``subprocess.TimeoutExpired`` fell into the broad
    ``except Exception``, got wrapped as a ``RuntimeError``, and propagated as an
    uncaught traceback (exit 1, no JSON envelope, all partial results lost). Fix: catch
    it before the broad except and return a well-formed ``result_incomplete`` envelope,
    matching the rg-exit-2 partial-result contract above.
    """

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["rg"], timeout=5, output="")

    monkeypatch.setattr(rb, "run_subprocess", _raise_timeout)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")

    # Must not raise -- this is the crash the fix eliminates.
    result = RipgrepBackend().search("a.log", "ERROR", SearchConfig())

    assert result.result_incomplete is True
    assert "timeout" in (result.incomplete_reason or "").lower()
    assert result.total_matches == 0
    assert result.matches == []
    assert result.incomplete_reason_class == "timeout"


def test_search_timeout_recovers_partial_matches_from_flushed_stdout(monkeypatch) -> None:
    """subprocess.run(capture_output=True) attaches whatever stdout the child had already
    flushed to TimeoutExpired.stdout -- the aggregate timeout handler should re-use the
    same NDJSON parser to recover any complete match records instead of discarding them.
    """
    flushed_stdout = _match(path="a.log", text="ERROR seen before timeout") + "\n"

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["rg"], timeout=5, output=flushed_stdout)

    monkeypatch.setattr(rb, "run_subprocess", _raise_timeout)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")

    result = RipgrepBackend().search("a.log", "ERROR", SearchConfig())

    assert result.result_incomplete is True
    assert result.total_matches == 1
    assert result.matches[0].text == "ERROR seen before timeout"


def test_files_with_matches_exit2_keeps_partial(monkeypatch) -> None:
    _patch_rg(monkeypatch, _fake(2, "a.log\x00c.log\x00", "rg: b.log: No such file"))
    result = RipgrepBackend()._search_files_with_matches(
        "x", "ERROR", SearchConfig(files_with_matches=True)
    )
    assert result.matched_file_paths == ["a.log", "c.log"]
    assert result.result_incomplete is True
    assert result.incomplete_reason_class == "unreadable_path"


def test_counts_exit2_keeps_partial(monkeypatch) -> None:
    _patch_rg(monkeypatch, _fake(2, "a.log\x003\n", "rg: b.log: No such file"))
    result = RipgrepBackend()._search_counts("a.log", "ERROR", SearchConfig(count=True))
    assert result.total_matches == 3
    assert result.result_incomplete is True
    assert result.incomplete_reason_class == "unreadable_path"


def test_merge_runtime_routing_or_merges_incompleteness() -> None:
    agg = SearchResult()
    sub = SearchResult(
        result_incomplete=True,
        incomplete_reason="rg exit 2",
        incomplete_reason_class="unreadable_path",
    )
    merge_runtime_routing(agg, sub)
    assert agg.result_incomplete is True
    assert agg.incomplete_reason == "rg exit 2"
    assert agg.incomplete_reason_class == "unreadable_path"


def test_merge_runtime_routing_keeps_first_incomplete_reason_class() -> None:
    # First-cause-wins (mirrors incomplete_reason's own first-wins merge): once an aggregate
    # already has a class from an earlier sub-result, a later sub-result's class must not
    # silently overwrite it.
    agg = SearchResult(
        result_incomplete=True, incomplete_reason="first", incomplete_reason_class="timeout"
    )
    sub = SearchResult(
        result_incomplete=True,
        incomplete_reason="second",
        incomplete_reason_class="unreadable_path",
    )
    merge_runtime_routing(agg, sub)
    assert agg.incomplete_reason == "first"
    assert agg.incomplete_reason_class == "timeout"


def test_json_formatter_emits_incompleteness_only_when_partial() -> None:
    from tensor_grep.cli.formatters.json_fmt import JsonFormatter, NdjsonFormatter
    from tensor_grep.core.result import MatchLine

    incomplete = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR", file="a.log")],
        total_matches=1,
        total_files=1,
        result_incomplete=True,
        incomplete_reason="rg exit 2 (partial results)",
        incomplete_reason_class="unreadable_path",
    )
    out = _json.loads(JsonFormatter().format(incomplete))
    assert out["result_incomplete"] is True
    assert out["incomplete_reason"] == "rg exit 2 (partial results)"
    # Task #276 slice 1: a closed-vocabulary class alongside the free-text reason.
    assert out["incomplete_reason_class"] == "unreadable_path"
    # NDJSON spreads the full envelope, so it carries it per row.
    nd_row = _json.loads(NdjsonFormatter().format(incomplete).splitlines()[0])
    assert nd_row["result_incomplete"] is True
    assert nd_row["incomplete_reason_class"] == "unreadable_path"
    # Complete result: byte-identical shape, no incompleteness keys -- the OMIT-WHEN-COMPLETE
    # control arm. `incomplete_reason_class` must be omitted exactly like its two siblings, not
    # merely null, so a complete `tg search --json` payload stays byte-identical.
    complete = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR", file="a.log")],
        total_matches=1,
        total_files=1,
    )
    out2 = _json.loads(JsonFormatter().format(complete))
    assert "result_incomplete" not in out2
    assert "incomplete_reason" not in out2
    assert "incomplete_reason_class" not in out2


def test_json_formatter_omits_unclassified_incomplete_reason_class() -> None:
    """Independent-gate BLOCKING 3: a `result_incomplete=True` producer that has NOT classified
    its cause (`incomplete_reason_class` stays `None`, e.g. `tg find`'s per-file chunk-parse
    error) must OMIT the key entirely -- never emit a literal JSON `null`. A `null` value on a
    documented closed-vocabulary field is worse than an absent key: it reads as a 5th,
    undocumented vocabulary member instead of "not classified"."""
    from tensor_grep.cli.formatters.json_fmt import JsonFormatter, NdjsonFormatter
    from tensor_grep.core.result import MatchLine

    unclassified = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR", file="a.log")],
        total_matches=1,
        total_files=1,
        result_incomplete=True,
        incomplete_reason="skipped a.log: some per-file error",
        incomplete_reason_class=None,
    )
    out = _json.loads(JsonFormatter().format(unclassified))
    assert out["result_incomplete"] is True
    assert out["incomplete_reason"] == "skipped a.log: some per-file error"
    assert "incomplete_reason_class" not in out
    nd_row = _json.loads(NdjsonFormatter().format(unclassified).splitlines()[0])
    assert nd_row["result_incomplete"] is True
    assert "incomplete_reason_class" not in nd_row
