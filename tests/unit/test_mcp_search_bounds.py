"""MCP search output bounds: per-match windows, byte caps, final-envelope budget, lazy rendering,
and the AST pattern preflight that rides on the same tools.

Split out of test_mcp_server_search.py (file-size ratchet)."""

import contextlib
import json
from unittest.mock import MagicMock, patch

import pytest

from tensor_grep.core.result import MatchLine, SearchResult


@pytest.fixture(autouse=True)
def _isolate_mcp_root(tmp_path, monkeypatch):
    monkeypatch.setenv("TENSOR_GREP_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)


@contextlib.contextmanager
def _stub_rg_search(matches):
    """Run ``tg_search`` over a stubbed ripgrep backend returning ``matches``."""
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    backend = RipgrepBackend()
    files = sorted({m.file for m in matches}) or ["min.js"]
    backend.search = MagicMock(
        return_value=SearchResult(
            matches=matches,
            matched_file_paths=files,
            total_files=len(files),
            total_matches=len(matches),
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
        )
    )
    pipeline_patch = patch("tensor_grep.cli.mcp_server.Pipeline")
    scanner_patch = patch("tensor_grep.cli.mcp_server.DirectoryScanner")
    with pipeline_patch as mp, scanner_patch as ms:
        p = mp.return_value
        p.get_backend.return_value = backend
        p.selected_backend_name = "RipgrepBackend"
        p.selected_backend_reason = "rg_json"
        p.selected_gpu_device_ids = []
        p.selected_gpu_chunk_plan_mb = []
        ms.return_value.walk.return_value = files
        yield p


def _run_tg_search_with_line(line, start_byte):
    from tensor_grep.cli import mcp_server

    hit = MatchLine(
        line_number=1,
        text=line,
        file="min.js",
        submatches=({"match": {"text": "NEEDLE"}, "start": start_byte, "end": start_byte + 6},),
    )
    with _stub_rg_search([hit]):
        return mcp_server.tg_search("NEEDLE", ".")


def _run_tg_search_many(count, text, **kwargs):
    from tensor_grep.cli import mcp_server

    hits = [MatchLine(line_number=i + 1, text=text, file="big.txt") for i in range(count)]
    with _stub_rg_search(hits):
        return mcp_server.tg_search("NEEDLE", ".", max_results=5000, **kwargs)


def _run_tg_ast_search_many(count, text, structured_json):
    from tensor_grep.cli import mcp_server

    hits = [MatchLine(line_number=i + 1, text=text, file="a.py") for i in range(count)]
    fake = type(
        "AstGrepWrapperBackend",
        (),
        {
            "search": MagicMock(
                return_value=SearchResult(
                    matches=hits,
                    matched_file_paths=["a.py"],
                    total_files=1,
                    total_matches=count,
                    routing_backend="AstGrepWrapperBackend",
                    routing_reason="ast",
                )
            )
        },
    )()
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mp,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as ms,
    ):
        mp.return_value.get_backend.return_value = fake
        ms.return_value.scan_truncated = False
        ms.return_value.walk.return_value = ["a.py"]
        return mcp_server.tg_ast_search("$A", "python", ".", structured_json=structured_json)


def test_tg_search_bounds_minified_line_width_and_keeps_the_match():
    line = ("a" * 1_500_000) + "NEEDLE" + ("b" * 1_500_000)
    out = _run_tg_search_with_line(line, 1_500_000)
    assert len(out) < 20_000
    row = json.loads(out)["matches"][0]
    assert row["text_truncated"] is True
    assert row["text_chars"] == len(line)
    assert "NEEDLE" in row["text"]
    assert len(row["text"]) <= 400


def test_tg_search_window_centres_on_match_after_multibyte_prefix():
    prefix = "é" * 2000  # 4000 bytes, 2000 chars
    line = prefix + "NEEDLE" + ("b" * 2000)
    row = json.loads(_run_tg_search_with_line(line, len(prefix.encode("utf-8"))))["matches"][0]
    assert "NEEDLE" in row["text"]


def test_tg_search_total_match_bytes_cap_sets_truncated():
    from tensor_grep.cli import mcp_search_bounds

    rows = [{"file": "f", "line_number": i, "text": "x" * 400} for i in range(2000)]
    kept, capped = mcp_search_bounds._cap_match_rows(rows)
    assert capped is True
    assert len(kept) < len(rows)
    short = [{"file": "f", "line_number": 1, "text": "ok"}]
    assert mcp_search_bounds._cap_match_rows(short) == (short, False)


def test_tg_search_json_output_is_byte_capped_and_says_so():

    out = _run_tg_search_many(2000, "x" * 400)
    assert len(out.encode("utf-8")) <= 262144 + 8192
    payload = json.loads(out)
    assert payload["output_truncated"] is True
    assert payload["truncated"] is True
    assert len(payload["matches"]) < 2000
    assert payload["rendered_match_count"] == len(payload["matches"])
    assert payload["omitted_matches"] == 2000 - len(payload["matches"])


def test_tg_search_plain_text_output_is_byte_capped_with_ascii_notice():

    out = _run_tg_search_many(2000, "x" * 400, structured_json=False)
    assert len(out.encode("utf-8")) <= 262144 + 8192
    assert "output truncated at 262144 bytes" in out
    out.encode("ascii")  # the notice must stay ASCII (CLI output law)


def test_tg_search_plain_text_cap_counts_bytes_not_chars():

    out = _run_tg_search_many(2000, "é" * 400, structured_json=False)
    assert len(out.encode("utf-8")) <= 262144 + 8192
    assert "output truncated at 262144 bytes" in out


def test_tg_search_short_matches_are_not_capped_or_truncated():
    out = _run_tg_search_many(10, "short line")
    payload = json.loads(out)
    assert not payload.get("output_truncated")
    assert len(payload["matches"]) == 10
    assert all("text_truncated" not in row for row in payload["matches"])
    plain = _run_tg_search_many(10, "short line", structured_json=False)
    assert "output truncated at" not in plain


def test_tg_ast_search_json_output_is_byte_capped_and_says_so():

    # 150 rows (the tool's hard rendered limit) of 400 two-byte chars: ~2,400 rendered bytes each
    # under ensure_ascii, ~360 KB in total, so the cap MUST fire.
    out = _run_tg_ast_search_many(150, "é" * 400, structured_json=True)
    assert len(out.encode("utf-8")) <= 262144 + 8192
    payload = json.loads(out)
    assert payload["output_truncated"] is True
    assert len(payload["matches"]) < 150


def test_tg_ast_search_plain_text_truncates_each_line_and_stays_bounded():
    """Plain text renders at most 15 files x 10 matches, so the cumulative byte cap is defence in
    depth the current limits cannot reach; assert the per-line bound and the byte bound only."""

    out = _run_tg_ast_search_many(10, "z" * 5000, structured_json=False)
    assert len(out.encode("utf-8")) <= 262144 + 8192
    assert max(len(line) for line in out.splitlines()) < 500
    short = _run_tg_ast_search_many(3, "ok", structured_json=False)
    assert "output truncated at" not in short
    assert "  1: ok" in short


def test_tg_ast_search_plain_text_discloses_omitted_matches() -> None:
    plain = _run_tg_ast_search_many(25, "ok", structured_json=False)
    assert "  10: ok" in plain
    assert "  11: ok" not in plain
    assert "omitted 15 matches" in plain

    structured = json.loads(_run_tg_ast_search_many(25, "ok", structured_json=True))
    assert structured["rendered_match_count"] == 25
    assert structured["omitted_matches"] == 0


def _real_ast_search(tmp_path, monkeypatch, pattern):
    import pytest

    from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
    from tensor_grep.cli import mcp_server

    if not AstGrepWrapperBackend().is_available():
        pytest.skip("ast-grep binary not installed")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "m.py").write_text("def f():\n    pass\n", encoding="utf-8")
    return json.loads(mcp_server.tg_ast_search(pattern, "python", ".", structured_json=True))


def test_real_backend_multiline_malformed_pattern_with_zero_matches_is_invalid_input(
    tmp_path, monkeypatch
):
    out = _real_ast_search(tmp_path, monkeypatch, "def (\n    pass")
    assert out["error"]["code"] == "invalid_input"
    assert "multiline" in out["error"]["message"] or "ERROR node" in out["error"]["message"]
    assert str(tmp_path) not in out["error"]["message"]


def test_real_backend_valid_multiline_pattern_with_matches_is_returned_normally(
    tmp_path, monkeypatch
):
    out = _real_ast_search(tmp_path, monkeypatch, "def $A():\n    pass")
    assert "error" not in out
    assert out["total_matches"] == 1


# --- Codex round 1, finding 2: the FINAL serialized response is bounded, not just matches[] ---

_BIG_PATTERN = "(?x)#" + "a" * 1_000_000 + "\nNEEDLE"
_FINAL_BUDGET = 262144 + 8192


def _assert_bounded(out):
    assert len(out.encode("utf-8")) <= _FINAL_BUDGET, len(out.encode("utf-8"))


def _run_tg_search_big_pattern(matches, **kwargs):
    from tensor_grep.cli import mcp_server

    with _stub_rg_search(matches):
        return mcp_server.tg_search(_BIG_PATTERN, ".", **kwargs)


def test_tg_search_json_with_an_oversized_pattern_is_bounded_and_flagged():
    hit = MatchLine(line_number=1, text="NEEDLE", file="a.txt")
    for matches in ([hit], []):
        out = _run_tg_search_big_pattern(matches)
        _assert_bounded(out)
        payload = json.loads(out)
        assert payload["output_truncated"] is True
        assert payload["pattern_truncated"] is True
        assert payload["pattern"].startswith("(?x)#aaaa")
        assert len(payload["pattern"]) <= 1024


def test_tg_search_plain_text_with_an_oversized_pattern_is_bounded():
    for matches in ([MatchLine(line_number=1, text="NEEDLE", file="a.txt")], []):
        out = _run_tg_search_big_pattern(matches, structured_json=False)
        _assert_bounded(out)
        assert "a" * 5000 not in out


def test_tg_search_error_response_with_an_oversized_pattern_is_bounded(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    outside = str(tmp_path.parent)
    out = mcp_server.tg_search(_BIG_PATTERN, outside)
    _assert_bounded(out)
    payload = json.loads(out)
    assert payload["error"]["code"] == "invalid_input"
    assert payload["output_truncated"] is True
    assert payload["pattern_truncated"] is True


def _run_tg_ast_search_pattern(pattern, hits, warning, structured_json):
    from tensor_grep.cli import mcp_server

    fake = type(
        "AstGrepWrapperBackend",
        (),
        {
            "search": MagicMock(
                return_value=SearchResult(
                    matches=hits,
                    matched_file_paths=["a.py"] if hits else [],
                    total_files=1 if hits else 0,
                    total_matches=len(hits),
                    routing_backend="AstGrepWrapperBackend",
                    routing_reason="ast",
                )
            ),
            "pattern_warning": MagicMock(return_value=warning),
        },
    )()
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mp,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as ms,
    ):
        mp.return_value.get_backend.return_value = fake
        ms.return_value.scan_truncated = False
        ms.return_value.walk.return_value = ["a.py"]
        return mcp_server.tg_ast_search(pattern, "python", ".", structured_json=structured_json)


def test_tg_ast_search_json_with_an_oversized_pattern_is_bounded_and_flagged():
    hit = MatchLine(line_number=1, text="x", file="a.py")
    for hits in ([hit], []):
        out = _run_tg_ast_search_pattern(_BIG_PATTERN, hits, None, True)
        _assert_bounded(out)
        payload = json.loads(out)
        assert payload["output_truncated"] is True
        assert payload["pattern_truncated"] is True


def test_tg_ast_search_plain_text_with_an_oversized_pattern_is_bounded():
    hit = MatchLine(line_number=1, text="x", file="a.py")
    for hits in ([hit], []):
        out = _run_tg_ast_search_pattern(_BIG_PATTERN, hits, None, False)
        _assert_bounded(out)


def test_tg_ast_search_invalid_pattern_error_with_oversized_echo_is_bounded():
    warning = "Warning: Pattern contains an ERROR node " + "w" * 1_000_000
    out = _run_tg_ast_search_pattern(_BIG_PATTERN, [], warning, True)
    _assert_bounded(out)
    payload = json.loads(out)
    assert payload["error"]["code"] == "invalid_input"
    assert payload["output_truncated"] is True
    assert payload["pattern_truncated"] is True
    assert payload["error"]["message_truncated"] is True
    plain = _run_tg_ast_search_pattern(_BIG_PATTERN, [], warning, False)
    _assert_bounded(plain)


def test_small_responses_are_returned_untouched_by_the_final_bound():
    out = _run_tg_search_many(10, "short line")
    payload = json.loads(out)
    assert "pattern_truncated" not in payload
    assert not payload.get("output_truncated")


def test_final_row_trim_recomputes_file_and_omission_counters_exactly():
    from tensor_grep.cli import mcp_server

    hits = [MatchLine(line_number=1, text="x" * 400, file=f"f{i}.txt") for i in range(1000)]
    big_pattern = "\U0001f600" * 1024  # 1024 chars, ~12 KB escaped: not clipped, eats the budget
    with _stub_rg_search(hits):
        out = mcp_server.tg_search(big_pattern, ".", max_results=5000, max_files=5000)
    _assert_bounded(out)
    payload = json.loads(out)
    kept = payload["matches"]
    assert payload["output_truncated"] is True
    assert 0 < len(kept) < 1000
    assert payload["rendered_match_count"] == len(kept)
    assert payload["rendered_file_count"] == len({row["file"] for row in kept})
    assert payload["omitted_matches"] == 1000 - len(kept)
    assert payload["omitted_files"] == 1000 - len({row["file"] for row in kept})
    assert payload["truncated"] is True
    assert payload["incomplete"]["status"] is True
    assert payload["incomplete"]["cause"] == "truncated"


# --- Codex round 7: per-match truncation must keep the match or say so; no empty windows ---


def _plain_search_one_line(line, start_byte):
    from tensor_grep.cli import mcp_server

    hit = MatchLine(
        line_number=1,
        text=line,
        file="min.js",
        submatches=({"match": {"text": "NEEDLE"}, "start": start_byte, "end": start_byte + 6},),
    )
    with _stub_rg_search([hit]):
        return mcp_server.tg_search("NEEDLE", ".", structured_json=False)


def test_plain_text_clipped_row_keeps_the_match_and_says_it_was_truncated():
    out = _plain_search_one_line("a" * 1500 + "NEEDLE" + "b" * 300, 1500)
    assert "NEEDLE" in out
    assert "[truncated" in out
    out.encode("ascii")  # the marker stays ASCII


def test_plain_text_clipped_row_without_offsets_carries_the_marker():
    out = _run_tg_ast_search_many(1, "z" * 1000, False)
    assert "[truncated" in out
    assert "z" * 400 in out
    assert "z" * 1000 not in out


def test_short_rows_are_unchanged_in_plain_text_and_json():
    plain = _plain_search_one_line("short NEEDLE line", 6)
    assert "  1: short NEEDLE line" in plain
    assert "[truncated" not in plain
    row = json.loads(_run_tg_search_with_line("short NEEDLE line", 6))["matches"][0]
    assert row["text"] == "short NEEDLE line"
    assert "text_truncated" not in row


def test_json_window_without_offsets_uses_the_stripped_text_not_an_empty_slice():
    from tensor_grep.cli import mcp_server

    hit = MatchLine(line_number=1, text=" " * 1000 + "NEEDLE" + "b" * 500, file="a.txt")
    with _stub_rg_search([hit]):
        row = json.loads(mcp_server.tg_search("NEEDLE", "."))["matches"][0]
    assert row["text"] != ""
    assert "NEEDLE" in row["text"]
    assert row["text_truncated"] is True
    assert len(row["text"]) <= 400


def test_json_window_with_offsets_and_leading_whitespace_keeps_the_match():
    line = " " * 1000 + "NEEDLE" + "b" * 500
    row = json.loads(_run_tg_search_with_line(line, 1000))["matches"][0]
    assert "NEEDLE" in row["text"]
    assert row["text_truncated"] is True
    assert row["text_chars"] == len(line)


# --- Codex round 8: a whitespace-only first submatch must not blank the window ---


def _rg_hit(line, spans):
    return MatchLine(
        line_number=1,
        text=line,
        file="a.txt",
        submatches=tuple({"match": {"text": "x"}, "start": a, "end": b} for a, b in spans),
    )


_WS_LINE = " " * 1000 + "NEEDLE" + "b" * 500


def test_whitespace_first_submatch_still_shows_the_later_real_match_in_json_and_plain():
    from tensor_grep.cli import mcp_server

    hit = _rg_hit(_WS_LINE, [(0, 1000), (1000, 1006)])  # regex ` +|NEEDLE`
    with _stub_rg_search([hit]):
        row = json.loads(mcp_server.tg_search(" +|NEEDLE", "."))["matches"][0]
    assert "NEEDLE" in row["text"]
    assert row["text_truncated"] is True
    with _stub_rg_search([hit]):
        plain = mcp_server.tg_search(" +|NEEDLE", ".", structured_json=False)
    assert "NEEDLE" in plain
    assert "[truncated" in plain


def test_only_whitespace_submatches_fall_back_to_the_first_visible_character():
    from tensor_grep.cli import mcp_server

    hit = _rg_hit(_WS_LINE, [(0, 1000)])
    with _stub_rg_search([hit]):
        row = json.loads(mcp_server.tg_search(" +", "."))["matches"][0]
    assert "NEEDLE" in row["text"]
    assert row["text_truncated"] is True


def test_all_whitespace_wide_line_is_empty_honestly_and_flagged():
    from tensor_grep.cli import mcp_server

    hit = _rg_hit(" " * 2000, [(0, 2000)])
    with _stub_rg_search([hit]):
        row = json.loads(mcp_server.tg_search(" +", "."))["matches"][0]
    assert row["text"] == ""
    assert row["text_truncated"] is True
    assert row["text_chars"] == 2000
    with _stub_rg_search([hit]):
        plain = mcp_server.tg_search(" +", ".", structured_json=False)
    assert "[truncated 2000 chars]" in plain


def test_normal_single_submatch_window_is_unchanged():
    line = "a" * 1500 + "NEEDLE" + "b" * 300
    row = json.loads(_run_tg_search_with_line(line, 1500))["matches"][0]
    assert "NEEDLE" in row["text"]
    assert row["text_truncated"] is True
    assert row["text"].startswith("a" * 100 + "NEEDLE")


# --- Codex round 9: linear-time window anchor; pattern validity independent of scanned files ---


def test_window_anchor_over_128k_whitespace_submatches_is_linear_and_keeps_the_match(
    monkeypatch,
):
    import time

    from tensor_grep.cli import mcp_search_bounds

    calls = {"encode": 0}
    real_utf8 = getattr(mcp_search_bounds, "_utf8", lambda text: text.encode("utf-8"))

    def counting_utf8(text):
        calls["encode"] += 1
        return real_utf8(text)

    monkeypatch.setattr(mcp_search_bounds, "_utf8", counting_utf8, raising=False)
    spaces = 128_000
    line = " " * spaces + "NEEDLE" + "b" * 500
    subs = (
        *({"match": {"text": " "}, "start": i, "end": i + 1} for i in range(spaces)),
        {"match": {"text": "NEEDLE"}, "start": spaces, "end": spaces + 6},
    )
    hit = MatchLine(line_number=1, text=line, file="a.txt", submatches=subs)
    started = time.perf_counter()
    row = mcp_search_bounds._bounded_match_row("a.txt", hit)
    elapsed = time.perf_counter() - started
    assert "NEEDLE" in row["text"]
    assert row["text_truncated"] is True
    assert calls["encode"] <= 1  # the line is encoded at most once, not once per submatch
    assert elapsed < 1.0, elapsed  # was ~3.4 s when quadratic; generous bound for a loaded CI box


def test_window_anchor_normal_cases_are_unchanged_by_the_bounded_scan():
    from tensor_grep.cli import mcp_search_bounds

    line = "a" * 1500 + "NEEDLE" + "b" * 300
    hit = MatchLine(
        line_number=1,
        text=line,
        file="a.txt",
        submatches=({"match": {"text": "NEEDLE"}, "start": 1500, "end": 1506},),
    )
    row = mcp_search_bounds._bounded_match_row("a.txt", hit)
    assert row["text"].startswith("a" * 100 + "NEEDLE")
    # a later real submatch beyond the examined prefix still anchors via the visible-char fallback
    ws = " " * 3000 + "NEEDLE" + "b" * 500
    many = (*({"start": i, "end": i + 1} for i in range(3000)), {"start": 3000, "end": 3006})
    row2 = mcp_search_bounds._bounded_match_row(
        "a.txt", MatchLine(line_number=1, text=ws, file="a.txt", submatches=many)
    )
    assert "NEEDLE" in row2["text"]


def _real_ast_search_empty_dir(tmp_path, monkeypatch, pattern):
    import pytest

    from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
    from tensor_grep.cli import mcp_server

    if not AstGrepWrapperBackend().is_available():
        pytest.skip("ast-grep binary not installed")
    monkeypatch.chdir(tmp_path)
    return json.loads(mcp_server.tg_ast_search(pattern, "python", ".", structured_json=True))


def test_malformed_multiline_pattern_on_an_empty_directory_is_invalid_input(tmp_path, monkeypatch):
    out = _real_ast_search_empty_dir(tmp_path, monkeypatch, "def (\n    pass")
    assert out["error"]["code"] == "invalid_input"
    assert "ERROR node" in out["error"]["message"]


def test_valid_multiline_pattern_on_an_empty_directory_is_a_clean_empty_result(
    tmp_path, monkeypatch
):
    out = _real_ast_search_empty_dir(tmp_path, monkeypatch, "def $A():\n    pass")
    assert "error" not in out
    assert out["total_matches"] == 0
    assert out["result_incomplete"] is False


def test_malformed_single_line_pattern_on_an_empty_directory_still_invalid_input(
    tmp_path, monkeypatch
):
    out = _real_ast_search_empty_dir(tmp_path, monkeypatch, "def (")
    assert out["error"]["code"] == "invalid_input"


# --- Codex round 10: probe failures are not "valid"; Unicode whitespace is not "visible" ---


@pytest.mark.parametrize(("ws_char", "width"), [(chr(0x2003), 3), (chr(0x00A0), 2)])
def test_unicode_whitespace_submatch_does_not_hide_the_visible_match(ws_char, width):
    from tensor_grep.cli import mcp_server

    line = "x" + ws_char * 1000 + "NEEDLE" + "b" * 500
    ws_end = 1 + 1000 * width
    hit = _rg_hit(line, [(1, ws_end), (ws_end, ws_end + 6)])  # regex \s+|NEEDLE
    with _stub_rg_search([hit]):
        row = json.loads(mcp_server.tg_search(r"\s+|NEEDLE", "."))["matches"][0]
    assert "NEEDLE" in row["text"]
    assert row["text_truncated"] is True
    with _stub_rg_search([hit]):
        plain = mcp_server.tg_search(r"\s+|NEEDLE", ".", structured_json=False)
    assert "NEEDLE" in plain
    assert "[truncated" in plain


def test_probe_timeout_is_an_error_not_an_empty_success(tmp_path, monkeypatch):
    from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.cli import mcp_server

    if not AstGrepWrapperBackend().is_available():
        pytest.skip("ast-grep binary not installed")
    monkeypatch.chdir(tmp_path)

    def timed_out(self, cmd, *, input_text=None):
        raise BackendExecutionError("ast-grep command timed out after 1s")

    monkeypatch.setattr(AstGrepWrapperBackend, "_run_ast_grep_command", timed_out)
    out = json.loads(mcp_server.tg_ast_search("def $A():", "python", ".", structured_json=True))
    assert "error" in out
    assert out.get("total_matches") != 0 or "error" in out
    assert out["error"]["code"] != "invalid_input"


def test_empty_pattern_on_an_empty_directory_is_invalid_input(tmp_path, monkeypatch):
    out = _real_ast_search_empty_dir(tmp_path, monkeypatch, "")
    assert out["error"]["code"] == "invalid_input"


def test_valid_pattern_on_an_empty_directory_is_still_a_clean_empty_result(tmp_path, monkeypatch):
    out = _real_ast_search_empty_dir(tmp_path, monkeypatch, "zzz($A)")
    assert "error" not in out
    assert out["total_matches"] == 0
    assert out["result_incomplete"] is False


# --- Codex round 11: the final trim must keep the completeness envelope self-consistent ---


def test_final_envelope_trim_alone_reports_the_response_as_incomplete():
    from tensor_grep.cli import mcp_server

    hits = [MatchLine(line_number=i + 1, text="x" * 400, file="f") for i in range(548)]
    with _stub_rg_search(hits):
        out = mcp_server.tg_search(chr(0x1F600) * 1024, ".", max_results=548)
    _assert_bounded(out)
    payload = json.loads(out)
    kept = payload["matches"]
    assert 0 < len(kept) < 548
    assert payload["output_truncated"] is True
    assert payload["truncated"] is True
    assert payload["omitted_matches"] == 548 - len(kept)
    assert payload["incomplete"]["status"] is True
    assert payload["incomplete"]["cause"] == "truncated"
    assert payload["incomplete"]["budget_remediable"] is False


def test_trimmed_response_incomplete_envelope_matches_what_the_stamping_helper_derives():
    from tensor_grep.cli.incompleteness import unified_incomplete_envelope

    hits = [MatchLine(line_number=1, text="x" * 400, file=f"f{i}.txt") for i in range(1000)]
    from tensor_grep.cli import mcp_server

    with _stub_rg_search(hits):
        out = mcp_server.tg_search(chr(0x1F600) * 1024, ".", max_results=5000, max_files=5000)
    payload = json.loads(out)
    assert payload["incomplete"] == unified_incomplete_envelope(payload)
    assert payload["incomplete"]["status"] is True


def test_untrimmed_response_keeps_a_clear_incomplete_envelope():
    payload = json.loads(_run_tg_search_many(10, "short line"))
    assert "output_truncated" not in payload
    assert payload["incomplete"]["status"] is False
    assert payload["incomplete"]["cause"] is None


# --- Codex round 12: the byte cap must bound the RENDERING work, not just the output ---


def _count_calls(monkeypatch, name):
    from tensor_grep.cli import mcp_search_bounds

    calls = {"n": 0}
    real = getattr(mcp_search_bounds, name)

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(mcp_search_bounds, name, counting)
    return calls


def test_json_rendering_work_is_bounded_by_the_retained_rows_not_by_max_results(monkeypatch):
    from tensor_grep.cli import mcp_server
    from tensor_grep.cli.incompleteness import unified_incomplete_envelope

    calls = _count_calls(monkeypatch, "_bounded_match_row")
    hits = [MatchLine(line_number=i + 1, text="x" * 400, file="f") for i in range(20_000)]
    with _stub_rg_search(hits):
        out = mcp_server.tg_search("x", ".", max_results=20_000)
    payload = json.loads(out)
    kept = payload["matches"]
    assert 0 < len(kept) < 20_000
    assert calls["n"] <= len(kept) + 1, calls["n"]  # not 20,000 render calls
    assert len(out.encode("utf-8")) <= 262144 + 8192
    assert payload["rendered_match_count"] == len(kept)
    assert payload["rendered_file_count"] == 1
    assert payload["omitted_matches"] == 20_000 - len(kept)
    assert payload["omitted_files"] == 0
    assert payload["truncated"] is True
    assert payload["output_truncated"] is True
    assert payload["incomplete"] == unified_incomplete_envelope(payload)
    assert payload["incomplete"]["status"] is True


def test_plain_text_rendering_work_is_bounded_by_the_retained_rows(monkeypatch):
    from tensor_grep.cli import mcp_server

    calls = _count_calls(monkeypatch, "_plain_match_text")
    hits = [MatchLine(line_number=i + 1, text="x" * 400, file="f") for i in range(20_000)]
    with _stub_rg_search(hits):
        out = mcp_server.tg_search("x", ".", max_results=20_000, structured_json=False)
    retained = sum(1 for line in out.splitlines() if line.startswith("  ") and ": x" in line)
    assert 0 < retained < 20_000
    assert calls["n"] <= retained + 1, calls["n"]
    assert len(out.encode("utf-8")) <= 262144 + 8192
    assert "output truncated" in out


def test_max_results_far_above_the_ceiling_stops_at_the_ceiling(monkeypatch):
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    ceiling = mcp_search_bounds._MCP_MAX_RENDERED_ROWS
    calls = _count_calls(monkeypatch, "_bounded_match_row")
    hits = [MatchLine(line_number=i + 1, text="x", file="f") for i in range(ceiling + 3000)]
    with _stub_rg_search(hits):
        payload = json.loads(mcp_server.tg_search("x", ".", max_results=10**9))
    assert len(payload["matches"]) <= ceiling
    assert calls["n"] <= ceiling + 1
    assert payload["omitted_matches"] == len(hits) - len(payload["matches"])
    assert payload["truncated"] is True
    assert payload["output_truncated"] is True
    assert payload["incomplete"]["status"] is True


def test_small_results_are_unchanged_by_lazy_rendering(monkeypatch):
    calls = _count_calls(monkeypatch, "_bounded_match_row")
    payload = json.loads(_run_tg_search_many(10, "short line"))
    assert len(payload["matches"]) == 10
    assert calls["n"] == 10
    assert payload["rendered_match_count"] == 10
    assert payload["omitted_matches"] == 0
    assert "output_truncated" not in payload
    assert payload["incomplete"]["status"] is False
    plain = _run_tg_search_many(10, "short line", structured_json=False)
    assert plain.count("short line") == 10
    assert "output truncated" not in plain


# --- F5: context lines must not consume max_results or mask actual matches ---


def _parsed_context_result(file_records: list[tuple[str, str, int]]) -> SearchResult:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    all_matches: list[MatchLine] = []
    all_files: list[str] = []
    counts: dict[str, int] = {}
    total_matches = 0
    for filepath, content, match_line_no in file_records:
        lines = content.splitlines(keepends=True)
        ndjson_records = []
        for idx, text in enumerate(lines, start=1):
            if idx == match_line_no:
                ndjson_records.append(
                    json.dumps({
                        "type": "match",
                        "data": {
                            "path": {"text": filepath},
                            "lines": {"text": text},
                            "line_number": idx,
                            "submatches": [{"match": {"text": "needle"}, "start": 0, "end": 6}],
                        },
                    })
                )
            else:
                ndjson_records.append(
                    json.dumps({
                        "type": "context",
                        "data": {
                            "path": {"text": filepath},
                            "lines": {"text": text},
                            "line_number": idx,
                        },
                    })
                )
        matches, files, file_counts, file_total = RipgrepBackend._parse_ndjson_matches(
            "\n".join(ndjson_records), filepath
        )
        all_matches.extend(matches)
        all_files.extend(files)
        counts.update(file_counts)
        total_matches += file_total
    return SearchResult(
        matches=all_matches,
        matched_file_paths=all_files,
        match_counts_by_file=counts,
        total_files=len(all_files),
        total_matches=total_matches,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )


@contextlib.contextmanager
def _stub_rg_search_result(search_result: SearchResult):
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    backend = RipgrepBackend()
    backend.search = MagicMock(return_value=search_result)
    pipeline_patch = patch("tensor_grep.cli.mcp_server.Pipeline")
    scanner_patch = patch("tensor_grep.cli.mcp_server.DirectoryScanner")
    with pipeline_patch as mp, scanner_patch as ms:
        p = mp.return_value
        p.get_backend.return_value = backend
        p.selected_backend_name = "RipgrepBackend"
        p.selected_backend_reason = "rg_json"
        p.selected_gpu_device_ids = []
        p.selected_gpu_chunk_plan_mb = []
        ms.return_value.walk.return_value = list(search_result.matched_file_paths)
        yield p


def test_tg_search_and_query_context_with_max_results_one_keeps_actual_match():
    from tensor_grep.cli import mcp_server

    result = _parsed_context_result([("a.txt", "before\nneedle\nafter\n", 2)])
    with _stub_rg_search_result(result):
        search_payload = json.loads(mcp_server.tg_search("needle", ".", context=1, max_results=1))
    with _stub_rg_search_result(result):
        query_payload = json.loads(
            mcp_server.tg_query(action="text", pattern="needle", path=".", context=1, max_results=1)
        )
    for payload in (search_payload, query_payload):
        assert payload["total_matches"] == 1
        assert payload["rendered_match_count"] == 1
        assert payload["omitted_matches"] == 0
        assert payload["truncated"] is False
        texts = [row["text"] for row in payload["matches"]]
        assert "needle" in texts
        needle_rows = [row for row in payload["matches"] if row["text"] == "needle"]
        context_rows = [row for row in payload["matches"] if row["text"] in {"before", "after"}]
        assert len(needle_rows) == 1
        assert "kind" not in needle_rows[0]
        assert len(context_rows) == 2
        assert all(row.get("kind") == "context" for row in context_rows)

    with _stub_rg_search_result(result):
        plain_search = mcp_server.tg_search(
            "needle", ".", context=1, max_results=1, structured_json=False
        )
    with _stub_rg_search_result(result):
        plain_query = mcp_server.tg_query(
            action="text",
            pattern="needle",
            path=".",
            context=1,
            max_results=1,
            structured_json=False,
        )
    for plain in (plain_search, plain_query):
        assert "  2: needle" in plain
        assert "  1- before" in plain
        assert "  3- after" in plain
        assert "output truncated" not in plain


def test_tg_search_context_multi_file_max_results_one_reports_omitted_match():
    from tensor_grep.cli import mcp_server

    result = _parsed_context_result([
        ("a.txt", "before_a\nneedle\nafter_a\n", 2),
        ("b.txt", "before_b\nneedle\nafter_b\n", 2),
    ])
    with _stub_rg_search_result(result):
        payload = json.loads(mcp_server.tg_search("needle", ".", context=1, max_results=1))
    assert payload["total_matches"] == 2
    assert payload["total_files"] == 2
    assert payload["rendered_match_count"] == 1
    assert payload["rendered_file_count"] == 1
    assert payload["omitted_matches"] == 1
    assert payload["omitted_files"] == 1
    assert payload["truncated"] is True
    assert all(row["file"] == "a.txt" for row in payload["matches"])
    assert any(row["text"] == "needle" and "kind" not in row for row in payload["matches"])
    assert not any("before_b" in row["text"] for row in payload["matches"])


def test_tg_search_context_tight_byte_budget_preserves_match_over_context(monkeypatch):
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    result = _parsed_context_result([("a.txt", "before\nneedle\nafter\n", 2)])
    single_row_bytes = mcp_search_bounds._rendered_row_bytes({
        "file": "a.txt",
        "line_number": 2,
        "text": "needle",
    })
    monkeypatch.setattr(mcp_search_bounds, "_MCP_MATCHES_MAX_BYTES", single_row_bytes + 1)
    with _stub_rg_search_result(result):
        payload = json.loads(mcp_server.tg_search("needle", ".", context=1, max_results=1))
    assert payload["rendered_match_count"] == 1
    assert payload["omitted_matches"] == 0
    assert payload["output_truncated"] is True
    assert payload["truncated"] is True
    assert [row["text"] for row in payload["matches"]] == ["needle"]
    assert "kind" not in payload["matches"][0]

    monkeypatch.setattr(mcp_search_bounds, "_MCP_MATCHES_MAX_BYTES", 1)
    with _stub_rg_search_result(result):
        tiny = json.loads(mcp_server.tg_search("needle", ".", context=1, max_results=1))
    assert tiny["matches"] == []
    assert tiny["rendered_match_count"] == 0
    assert tiny["omitted_matches"] == 1
    assert tiny["truncated"] is True
    assert tiny["output_truncated"] is True


def test_tg_search_plain_context_tight_byte_budget_and_envelope_strip_prefer_matches(monkeypatch):
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    before_line = "b" * 180
    after_line = "a" * 180
    result = _parsed_context_result([("a.txt", f"{before_line}\nneedle\n{after_line}\n", 2)])
    needle_only = (
        "Found 1 matches across 1 files:\n"
        "Routing: RipgrepBackend (rg_json)\n"
        "\na.txt:\n"
        "  2: needle\n"
        f"{mcp_search_bounds._MCP_OUTPUT_TRUNCATED_NOTICE}\n"
        "\n... output truncated to 1 results across 1 files; omitted 0 matches across 0 files.\n"
    )
    monkeypatch.setattr(
        mcp_search_bounds,
        "_MCP_MATCHES_MAX_BYTES",
        len(needle_only.encode("utf-8")) + 16,
    )
    with _stub_rg_search_result(result):
        plain = mcp_server.tg_search("needle", ".", context=1, max_results=1, structured_json=False)
    assert "  2: needle" in plain
    assert f"  1- {before_line}" not in plain
    assert "output truncated" in plain

    # _bound_json_envelope strips context rows first before truncating actual matches.
    doc = {
        "total_matches": 1,
        "total_files": 1,
        "rendered_match_count": 1,
        "rendered_file_count": 1,
        "omitted_matches": 0,
        "omitted_files": 0,
        "truncated": False,
        "matches": [
            {"file": "a.txt", "line_number": 1, "text": "b" * 200, "kind": "context"},
            {"file": "a.txt", "line_number": 2, "text": "needle"},
            {"file": "a.txt", "line_number": 3, "text": "a" * 200, "kind": "context"},
        ],
    }
    doc["incomplete"] = mcp_search_bounds.unified_incomplete_envelope(doc)
    actual_only_doc = {
        **doc,
        "output_truncated": True,
        "matches": [{"file": "a.txt", "line_number": 2, "text": "needle"}],
        "truncated": True,
    }
    actual_only_doc["incomplete"] = mcp_search_bounds.unified_incomplete_envelope(actual_only_doc)
    monkeypatch.setattr(
        mcp_search_bounds,
        "_MCP_RESPONSE_MAX_BYTES",
        mcp_search_bounds._json_size(actual_only_doc),
    )
    bounded = mcp_search_bounds._bound_json_envelope(doc)
    assert bounded is not None
    assert [row["text"] for row in bounded["matches"]] == ["needle"]
    assert bounded["rendered_match_count"] == 1
    assert bounded["omitted_matches"] == 0
    assert bounded["truncated"] is True
    assert bounded["incomplete"]["status"] is True


def test_select_bounded_matches_attaches_after_context_without_next_match_before_context():
    from tensor_grep.cli import mcp_search_bounds

    entries = [
        MatchLine(line_number=1, text="before_1", file="a.txt", rg_kind="context"),
        MatchLine(line_number=2, text="needle_1", file="a.txt", rg_kind="match"),
        MatchLine(line_number=3, text="after_1", file="a.txt", rg_kind="context"),
        MatchLine(line_number=9, text="before_2", file="a.txt", rg_kind="context"),
        MatchLine(line_number=10, text="needle_2", file="a.txt", rg_kind="match"),
        MatchLine(line_number=11, text="after_2", file="a.txt", rg_kind="context"),
    ]
    for ctx_lines in (1, 0):
        selected_by_file, actual_count, file_count = mcp_search_bounds._select_bounded_matches(
            {"a.txt": entries},
            rendered_file_limit=15,
            rendered_result_limit=1,
            context_lines=ctx_lines,
        )
        assert actual_count == 1
        assert file_count == 1
        assert [m.text for m in selected_by_file["a.txt"]] == ["before_1", "needle_1", "after_1"]


def test_emit_mcp_plain_search_output_preserves_incomplete_reason_under_byte_cap(monkeypatch):
    from tensor_grep.cli import mcp_search_bounds

    monkeypatch.setattr(mcp_search_bounds, "_MCP_MATCHES_MAX_BYTES", 260)
    lines = [
        "Found 3 matches across 1 files:",
        "Routing: backend=RipgrepBackend",
        "\na.txt:",
        "  1: " + ("x" * 120),
        "  2: " + ("y" * 120),
        "  3: " + ("z" * 120),
    ]
    out = mcp_search_bounds.emit_mcp_plain_search_output(
        lines,
        result_incomplete=True,
        incomplete_reason=(
            "rg aggregate search exceeded the 10.0s timeout and was stopped; "
            "returning partial results."
        ),
    )
    assert len(out.encode("utf-8")) <= 260
    assert mcp_search_bounds._MCP_OUTPUT_TRUNCATED_NOTICE in out
    assert "timeout and was stopped" in out
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True


def test_tg_search_cpu_fallback_context_with_max_results_one_keeps_actual_match(
    tmp_path, monkeypatch
):
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    fixture = tmp_path / "sample.html"
    fixture.write_text(
        '<div align="center">\n'
        '<img src="logo.png">\n'
        "</div>\n"
        "line 4\n"
        "line 5\n"
        "line 6\n"
        "line 7\n"
        "line 8\n"
        "before second\n"
        '<img src="second.png">\n'
        "after second\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: False)

    payload = json.loads(
        mcp_server.tg_search("<img", str(fixture), context=1, max_results=1, structured_json=True)
    )
    assert payload["routing"]["backend"] == "CPUBackend"
    assert payload["total_matches"] == 2
    assert payload["rendered_match_count"] == 1
    assert payload["omitted_matches"] == 1
    assert payload["truncated"] is True
    assert [(row["line_number"], row["text"]) for row in payload["matches"]] == [
        (1, '<div align="center">'),
        (2, '<img src="logo.png">'),
        (3, "</div>"),
    ]
    assert payload["matches"][0]["kind"] == "context"
    assert "kind" not in payload["matches"][1]
    assert payload["matches"][2]["kind"] == "context"

    plain = mcp_server.tg_search(
        "<img", str(fixture), context=1, max_results=1, structured_json=False
    )
    assert '  2: <img src="logo.png">' in plain
    assert '  1- <div align="center">' in plain
    assert "  3- </div>" in plain
    assert '  10: <img src="second.png">' not in plain
    assert "  9- before second" not in plain


def test_is_context_item_classification_matrix():
    from tensor_grep.cli import mcp_search_bounds

    assert mcp_search_bounds._is_context_item({"kind": "context"}) is True
    assert mcp_search_bounds._is_context_item({"kind": "match"}) is False
    assert mcp_search_bounds._is_context_item({}) is False
    assert (
        mcp_search_bounds._is_context_item(
            MatchLine(line_number=1, text="ctx", file="a.txt", rg_kind="context")
        )
        is True
    )
    assert (
        mcp_search_bounds._is_context_item(
            MatchLine(
                line_number=2,
                text="hit",
                file="a.txt",
                rg_kind="match",
                citation_matched=False,
            )
        )
        is False
    )
    assert (
        mcp_search_bounds._is_context_item(
            MatchLine(
                line_number=2,
                text="inv",
                file="a.txt",
                rg_kind="inverted",
                citation_matched=False,
            )
        )
        is False
    )
    assert (
        mcp_search_bounds._is_context_item(
            MatchLine(
                line_number=1,
                text="cpu ctx",
                file="a.txt",
                rg_kind=None,
                citation_matched=False,
            )
        )
        is True
    )
    assert (
        mcp_search_bounds._is_context_item(
            MatchLine(
                line_number=2,
                text="cpu hit",
                file="a.txt",
                rg_kind=None,
                citation_matched=True,
            )
        )
        is False
    )
    assert (
        mcp_search_bounds._is_context_item(
            MatchLine(
                line_number=2,
                text="generic",
                file="a.txt",
                rg_kind=None,
                citation_matched=None,
            )
        )
        is False
    )


def test_tg_search_plain_642_context_rows_plus_omission_footer_preserves_actual_match():
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    matches = [
        MatchLine(line_number=i + 1, text="c" * 400, file="a.txt", rg_kind="context")
        for i in range(642)
    ]
    matches.append(
        MatchLine(line_number=643, text="NEEDLE" + ("x" * 100), file="a.txt", rg_kind="match")
    )
    matches.append(MatchLine(line_number=650, text="NEEDLE_SECOND", file="a.txt", rg_kind="match"))
    result = SearchResult(
        matches=matches,
        matched_file_paths=["a.txt"],
        total_files=1,
        total_matches=2,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )
    with _stub_rg_search_result(result):
        out = mcp_server.tg_search("NEEDLE", ".", context=642, max_results=1, structured_json=False)
    assert "NEEDLE" in out
    assert len(out.encode("utf-8")) <= 262_144
    assert "output truncated" in out
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True
    assert f"  1- {'c' * 400}" not in out


def test_tg_search_plain_context_plus_incomplete_reason_footer_preserves_actual_match():
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    matches = [
        MatchLine(line_number=i + 1, text="c" * 400, file="a.txt", rg_kind="context")
        for i in range(641)
    ]
    matches.append(
        MatchLine(line_number=642, text="NEEDLE" + ("x" * 60), file="a.txt", rg_kind="match")
    )
    reason = "partial scan: " + ("r" * 586)
    result = SearchResult(
        matches=matches,
        matched_file_paths=["a.txt"],
        total_files=1,
        total_matches=1,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
        result_incomplete=True,
        incomplete_reason=reason,
    )
    with _stub_rg_search_result(result):
        out = mcp_server.tg_search("NEEDLE", ".", context=641, max_results=1, structured_json=False)
    assert "NEEDLE" in out
    assert reason in out
    assert len(out.encode("utf-8")) <= 262_144
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True


def test_emit_mcp_plain_search_output_drops_context_lines_before_actual_match(monkeypatch):
    from tensor_grep.cli import mcp_search_bounds

    monkeypatch.setattr(mcp_search_bounds, "_MCP_MATCHES_MAX_BYTES", 350)
    lines = [
        "Found 1 matches across 1 files:",
        "Routing: backend=RipgrepBackend",
        "\na.txt:",
        "  1- " + ("c" * 150),
        "  2- " + ("d" * 150),
        "  3: NEEDLE",
    ]
    out = mcp_search_bounds.emit_mcp_plain_search_output(
        lines,
        result_incomplete=True,
        incomplete_reason="partial scan timeout",
    )
    assert "  3: NEEDLE" in out
    assert "partial scan timeout" in out
    assert "  1- " not in out
    assert "  2- " not in out
    assert len(out.encode("utf-8")) <= 350
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True


def _run_tg_ast_search_files(file_match_counts: list[tuple[str, int]]) -> dict:
    from pathlib import Path

    from tensor_grep.cli import mcp_server

    by_name = {
        filepath: [
            MatchLine(line_number=i + 1, text=f"def f_{i}(): pass", file=filepath)
            for i in range(count)
        ]
        for filepath, count in file_match_counts
    }
    files = [filepath for filepath, _ in file_match_counts]

    def _per_file_search(current_file, *_args, **_kwargs):
        name = Path(current_file).name
        file_hits = by_name.get(name, [])
        return SearchResult(
            matches=file_hits,
            matched_file_paths=[name] if file_hits else [],
            total_files=1 if file_hits else 0,
            total_matches=len(file_hits),
            routing_backend="AstGrepWrapperBackend",
            routing_reason="ast",
        )

    fake = type("AstGrepWrapperBackend", (), {"search": MagicMock(side_effect=_per_file_search)})()
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mp,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as ms,
    ):
        mp.return_value.get_backend.return_value = fake
        ms.return_value.scan_truncated = False
        ms.return_value.walk.return_value = files
        return json.loads(mcp_server.tg_ast_search("$A", "python", ".", structured_json=True))


def test_tg_ast_search_stops_counting_files_once_match_budget_exhausted():
    payload = _run_tg_ast_search_files([("a.py", 150), ("b.py", 1)])
    assert payload["rendered_match_count"] == 150
    assert payload["rendered_file_count"] == 1
    assert payload["omitted_matches"] == 1
    assert payload["omitted_files"] == 1
    assert payload["truncated"] is True
    assert {row["file"] for row in payload["matches"]} == {"a.py"}

    small = _run_tg_ast_search_files([("a.py", 2), ("b.py", 1)])
    assert small["rendered_match_count"] == 3
    assert small["rendered_file_count"] == 2
    assert small["omitted_matches"] == 0
    assert small["omitted_files"] == 0
    assert small["truncated"] is False


def test_tg_search_citations_enforces_final_response_byte_budget(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    long_name = ("a" * 77) + ".py"
    lines = ["needle" if i % 2 == 0 else "spacer" for i in range(4000)]
    (tmp_path / long_name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    raw = mcp_server.tg_search("needle", str(tmp_path), citations=True, max_results=2000)
    assert len(raw.encode("utf-8")) <= mcp_search_bounds._MCP_RESPONSE_MAX_BYTES
    payload = json.loads(raw)
    assert set(payload) == {
        "version",
        "citations",
        "result_incomplete",
        "incomplete_reason",
        "omitted",
    }
    assert payload["result_incomplete"] is True
    assert isinstance(payload["incomplete_reason"], str) and payload["incomplete_reason"]
    assert 0 < len(payload["citations"]) < 2000
    assert payload["omitted"] == 2000 - len(payload["citations"])

    small_dir = tmp_path / "small"
    small_dir.mkdir()
    (small_dir / "ok.py").write_text("needle\nspacer\nneedle\n", encoding="utf-8")
    small_raw = mcp_server.tg_search("needle", str(small_dir), citations=True, max_results=2000)
    small_payload = json.loads(small_raw)
    assert set(small_payload) == {
        "version",
        "citations",
        "result_incomplete",
        "incomplete_reason",
        "omitted",
    }
    assert len(small_payload["citations"]) == 2
    assert small_payload["result_incomplete"] is False
    assert small_payload["incomplete_reason"] is None
    assert small_payload["omitted"] == 0


def test_bound_json_envelope_trims_citations_with_incomplete_envelope(monkeypatch):
    from tensor_grep.cli import mcp_search_bounds

    long_path = "dir/" + ("x" * 1200) + ".py"
    doc = {
        "version": 1,
        "citations": [
            {"path": long_path, "start_line": i * 2 + 1, "end_line": i * 2 + 1} for i in range(20)
        ],
        "result_incomplete": False,
        "incomplete_reason": None,
        "omitted": 3,
    }
    doc["incomplete"] = mcp_search_bounds.unified_incomplete_envelope(doc)
    monkeypatch.setattr(mcp_search_bounds, "_MCP_RESPONSE_MAX_BYTES", 2000)

    bounded = mcp_search_bounds._bound_json_envelope(doc)
    assert bounded is not None
    assert len(json.dumps(bounded, indent=2).encode("utf-8")) <= 2000
    assert bounded["output_truncated"] is True
    assert bounded["truncated"] is True
    assert bounded["omitted"] == 3 + (20 - len(bounded["citations"]))
    assert bounded["incomplete"]["status"] is True
    assert all(c["path"] == long_path for c in bounded["citations"])
    assert "citations_truncated" not in bounded


def test_tg_search_rank_and_semantic_preserve_context_rows_without_consuming_budget(
    tmp_path, monkeypatch
):
    from tensor_grep.cli import mcp_server

    (tmp_path / "a.py").write_text(
        "before_a1\nneedle\nafter_a1\nspacer\nspacer\nbefore_a2\nneedle\nafter_a2\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text("before_b\nneedle\nafter_b\n", encoding="utf-8")

    # Simulate reranked match order: a.py:2 (rank 1), b.py:2 (rank 2), a.py:7 (rank 3).
    reranked_result = SearchResult(
        matches=[
            MatchLine(line_number=1, text="before_a1", file="a.py", rg_kind="context"),
            MatchLine(line_number=2, text="needle", file="a.py", rg_kind="match"),
            MatchLine(line_number=3, text="after_a1", file="a.py", rg_kind="context"),
            MatchLine(line_number=1, text="before_b", file="b.py", rg_kind="context"),
            MatchLine(line_number=2, text="needle", file="b.py", rg_kind="match"),
            MatchLine(line_number=3, text="after_b", file="b.py", rg_kind="context"),
            MatchLine(line_number=6, text="before_a2", file="a.py", rg_kind="context"),
            MatchLine(line_number=7, text="needle", file="a.py", rg_kind="match"),
            MatchLine(line_number=8, text="after_a2", file="a.py", rg_kind="context"),
        ],
        matched_file_paths=["a.py", "b.py"],
        total_files=2,
        total_matches=3,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )
    with (
        _stub_rg_search_result(reranked_result),
        patch("tensor_grep.core.reranker.rerank_by_bm25", return_value=reranked_result),
        patch("tensor_grep.cli.mcp_server._apply_semantic_rerank", return_value=reranked_result),
    ):
        top1_json = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), rank=True, context=1, max_results=1)
        )
        top2_json = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), rank=True, context=1, max_results=2)
        )
        top1_plain = mcp_server.tg_search(
            "needle", str(tmp_path), rank=True, context=1, max_results=1, structured_json=False
        )
        sem_json = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), semantic=True, context=1, max_results=1)
        )

    assert [(r["file"], r["line_number"], r.get("kind")) for r in top1_json["matches"]] == [
        ("a.py", 1, "context"),
        ("a.py", 2, None),
        ("a.py", 3, "context"),
    ]
    assert top1_json["rendered_match_count"] == 1
    assert top1_json["rendered_file_count"] == 1
    assert top1_json["omitted_matches"] == 2
    assert top1_json["omitted_files"] == 1

    assert [(r["file"], r["line_number"], r.get("kind")) for r in top2_json["matches"]] == [
        ("a.py", 1, "context"),
        ("a.py", 2, None),
        ("a.py", 3, "context"),
        ("b.py", 1, "context"),
        ("b.py", 2, None),
        ("b.py", 3, "context"),
    ]
    assert top2_json["rendered_match_count"] == 2
    assert top2_json["rendered_file_count"] == 2
    assert top2_json["omitted_matches"] == 1

    assert "  1- before_a1" in top1_plain
    assert "  2: needle" in top1_plain
    assert "  3- after_a1" in top1_plain
    assert "before_b" not in top1_plain

    assert [(r["file"], r["line_number"], r.get("kind")) for r in sem_json["matches"]] == [
        ("a.py", 1, "context"),
        ("a.py", 2, None),
        ("a.py", 3, "context"),
    ]


def test_tg_search_rank_context_deduplicates_overlapping_windows_and_handles_tight_budget(
    tmp_path, monkeypatch
):
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    (tmp_path / "a.py").write_text("before\nneedle\nshared\nneedle\nafter\n", encoding="utf-8")
    # Also test overlapping context windows when two matches share line 3, and tight byte bounds.
    overlap_result = SearchResult(
        matches=[
            MatchLine(line_number=1, text="before", file="a.py", rg_kind="context"),
            MatchLine(line_number=2, text="needle_1", file="a.py", rg_kind="match"),
            MatchLine(line_number=3, text="shared", file="a.py", rg_kind="context"),
            MatchLine(line_number=4, text="needle_2", file="a.py", rg_kind="match"),
            MatchLine(line_number=5, text="after", file="a.py", rg_kind="context"),
        ],
        matched_file_paths=["a.py"],
        total_files=1,
        total_matches=2,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )
    with (
        _stub_rg_search_result(overlap_result),
        patch("tensor_grep.core.reranker.rerank_by_bm25", return_value=overlap_result),
    ):
        overlap_json = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), rank=True, context=1, max_results=2)
        )
    assert [(r["line_number"], r.get("kind")) for r in overlap_json["matches"]] == [
        (1, "context"),
        (2, None),
        (3, "context"),
        (4, None),
        (5, "context"),
    ]

    tight_result = SearchResult(
        matches=[
            MatchLine(line_number=1, text="b" * 180, file="a.py", rg_kind="context"),
            MatchLine(line_number=2, text="needle", file="a.py", rg_kind="match"),
            MatchLine(line_number=3, text="a" * 180, file="a.py", rg_kind="context"),
        ],
        matched_file_paths=["a.py"],
        total_files=1,
        total_matches=1,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )
    single_row_bytes = mcp_search_bounds._rendered_row_bytes({
        "file": "a.py",
        "line_number": 2,
        "text": "needle",
    })
    with (
        _stub_rg_search_result(tight_result),
        patch("tensor_grep.core.reranker.rerank_by_bm25", return_value=tight_result),
    ):
        monkeypatch.setattr(mcp_search_bounds, "_MCP_MATCHES_MAX_BYTES", single_row_bytes + 1)
        payload = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), rank=True, context=1, max_results=1)
        )
        assert payload["rendered_match_count"] == 1
        assert payload["omitted_matches"] == 0
        assert payload["output_truncated"] is True
        assert payload["truncated"] is True
        assert [row["text"] for row in payload["matches"]] == ["needle"]
        assert "kind" not in payload["matches"][0]

        plain_needle_only = (
            "Found 1 matches across 1 files:\n"
            "Routing: RipgrepBackend (rg_json)\n"
            "\na.py:\n"
            "  2: needle\n"
            f"{mcp_search_bounds._MCP_OUTPUT_TRUNCATED_NOTICE}\n"
            "\n... output truncated to 1 results across 1 files; omitted 0 matches across 0 files.\n"
        )
        monkeypatch.setattr(
            mcp_search_bounds,
            "_MCP_MATCHES_MAX_BYTES",
            len(plain_needle_only.encode("utf-8")) + 16,
        )
        plain = mcp_server.tg_search(
            "needle", str(tmp_path), rank=True, context=1, max_results=1, structured_json=False
        )
        assert "  2: needle" in plain
        assert "1-" not in plain
        assert "output truncated" in plain


def test_bound_json_envelope_counts_omitted_matches_for_merged_citation_ranges() -> None:
    """Dropping merged multi-line citation ranges adds their underlying match counts to omitted."""
    from tensor_grep.cli import mcp_search_bounds

    long_path = "a" * 220 + ".py"
    citations = [
        {"path": long_path, "start_line": idx * 3 + 1, "end_line": idx * 3 + 2}
        for idx in range(1000)
    ]
    doc: dict[str, object] = {
        "version": 1,
        "citations": citations,
        "result_incomplete": False,
        "incomplete_reason": None,
        "omitted": 5,
    }
    bounded = mcp_search_bounds._bound_json_envelope(doc)
    assert bounded is not None
    assert len(json.dumps(bounded, indent=2).encode("utf-8")) <= (
        mcp_search_bounds._MCP_RESPONSE_MAX_BYTES
    )
    dropped_ranges = 1000 - len(bounded["citations"])
    assert dropped_ranges > 0
    assert set(bounded) == {
        "version",
        "citations",
        "result_incomplete",
        "incomplete_reason",
        "omitted",
    }
    assert bounded["omitted"] == 5 + dropped_ranges * 2
    assert bounded["result_incomplete"] is True
    assert isinstance(bounded["incomplete_reason"], str) and bounded["incomplete_reason"]


def test_bound_json_envelope_clips_long_incomplete_reason_without_extra_keys() -> None:
    from tensor_grep.cli import mcp_search_bounds

    long_path = "a" * 220 + ".py"
    doc: dict[str, object] = {
        "version": 1,
        "citations": [
            {"path": long_path, "start_line": idx * 2 + 1, "end_line": idx * 2 + 1}
            for idx in range(1000)
        ],
        "result_incomplete": True,
        "incomplete_reason": "reason-" + ("x" * 1500),
        "omitted": 0,
    }
    bounded = mcp_search_bounds._bound_json_envelope(doc)
    assert bounded is not None
    assert set(bounded) == {
        "version",
        "citations",
        "result_incomplete",
        "incomplete_reason",
        "omitted",
    }
    assert len(str(bounded["incomplete_reason"])) <= mcp_search_bounds._MCP_ECHO_MAX_CHARS


def test_tg_search_rank_plain_preserves_global_rank_order_and_budget(tmp_path, monkeypatch) -> None:
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    (tmp_path / "a.py").write_text("needle_a1\n" + "needle_a_extra\n" * 10, encoding="utf-8")
    (tmp_path / "b.py").write_text("needle_b1\n", encoding="utf-8")

    ranked_matches = [
        MatchLine(line_number=1, text="needle_a1 " + ("x" * 120), file="a.py", rg_kind="match"),
        MatchLine(line_number=1, text="needle_b1 " + ("y" * 120), file="b.py", rg_kind="match"),
        *[
            MatchLine(
                line_number=idx,
                text=f"needle_a{idx} " + ("z" * 120),
                file="a.py",
                rg_kind="match",
            )
            for idx in range(2, 12)
        ],
    ]
    reranked_result = SearchResult(
        matches=ranked_matches,
        matched_file_paths=["a.py", "b.py"],
        total_files=2,
        total_matches=len(ranked_matches),
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )

    with (
        _stub_rg_search_result(reranked_result),
        patch("tensor_grep.core.reranker.rerank_by_bm25", return_value=reranked_result),
    ):
        uncapped_plain = mcp_server.tg_search(
            "needle", str(tmp_path), rank=True, max_results=3, structured_json=False
        )
        assert uncapped_plain.index("needle_a1") < uncapped_plain.index("needle_b1")
        assert uncapped_plain.index("needle_b1") < uncapped_plain.index("needle_a2")
        assert "omitted 9 matches across 0 files" in uncapped_plain

        routing_line = (
            "Routing: backend=RipgrepBackend reason=rg_json "
            "gpu_device_ids=[] gpu_chunk_plan_mb=[] distributed=False workers=0"
        )
        omission_footer = (
            "\n... output truncated to 11 results across 2 files; omitted 1 matches across 0 files."
        )
        two_matches_body = (
            "Found 12 matches across 2 files:\n"
            f"{routing_line}\n"
            "\na.py:\n"
            f"  1: needle_a1 {'x' * 120}\n"
            "\nb.py:\n"
            f"  1: needle_b1 {'y' * 120}"
        )
        # Ensure (header + 2 matches) fits within budget = max_bytes - len(omission_footer),
        # while adding needle_a2 (~140 bytes) exceeds it, and final output fits max_bytes.
        capped_budget = (
            len(two_matches_body.encode())
            + 1
            + len(omission_footer.encode())
            + 1
            + len(mcp_search_bounds._MCP_OUTPUT_TRUNCATED_NOTICE.encode())
            + 1
            + 16
        )
        monkeypatch.setattr(mcp_search_bounds, "_MCP_MATCHES_MAX_BYTES", capped_budget)
        capped_plain = mcp_server.tg_search(
            "needle", str(tmp_path), rank=True, max_results=11, structured_json=False
        )
    assert "needle_a1" in capped_plain
    assert "needle_b1" in capped_plain
    assert "needle_a2" not in capped_plain
    assert "to 2 results across 2 files" in capped_plain
    assert "omitted 10 matches across 0 files" in capped_plain
    assert len(capped_plain.encode()) <= capped_budget


def test_tg_search_rank_plain_context_retry_preserves_interleaved_rank_order(
    tmp_path, monkeypatch
) -> None:
    from tensor_grep.cli import mcp_search_bounds, mcp_server

    (tmp_path / "a.py").write_text("ctx_a1\nneedle_a1\nctx_a2\nneedle_a2\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("ctx_b1\nneedle_b1\nctx_b2\n", encoding="utf-8")

    reranked_result = SearchResult(
        matches=[
            MatchLine(line_number=1, text="ctx_a1 " + ("c" * 180), file="a.py", rg_kind="context"),
            MatchLine(line_number=2, text="needle_a1", file="a.py", rg_kind="match"),
            MatchLine(line_number=3, text="ctx_a2 " + ("c" * 180), file="a.py", rg_kind="context"),
            MatchLine(line_number=1, text="ctx_b1 " + ("d" * 180), file="b.py", rg_kind="context"),
            MatchLine(line_number=2, text="needle_b1", file="b.py", rg_kind="match"),
            MatchLine(line_number=3, text="ctx_b2 " + ("d" * 180), file="b.py", rg_kind="context"),
            MatchLine(line_number=4, text="needle_a2", file="a.py", rg_kind="match"),
        ],
        matched_file_paths=["a.py", "b.py"],
        total_files=2,
        total_matches=3,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )
    routing_line = (
        "Routing: backend=RipgrepBackend reason=rg_json "
        "gpu_device_ids=[] gpu_chunk_plan_mb=[] distributed=False workers=0"
    )
    actual_only_bytes = len(
        (
            "Found 3 matches across 2 files:\n"
            f"{routing_line}\n"
            "\na.py:\n"
            "  2: needle_a1\n"
            "\nb.py:\n"
            "  2: needle_b1\n"
            "\na.py:\n"
            "  4: needle_a2\n"
            f"{mcp_search_bounds._MCP_OUTPUT_TRUNCATED_NOTICE}\n"
            "\n... output truncated to 3 results across 2 files; omitted 3 matches across 2 files.\n"
        ).encode()
    )
    with (
        _stub_rg_search_result(reranked_result),
        patch("tensor_grep.core.reranker.rerank_by_bm25", return_value=reranked_result),
    ):
        monkeypatch.setattr(mcp_search_bounds, "_MCP_MATCHES_MAX_BYTES", actual_only_bytes + 16)
        plain = mcp_server.tg_search(
            "needle", str(tmp_path), rank=True, context=1, max_results=3, structured_json=False
        )
    assert "ctx_a1" not in plain
    assert "ctx_b1" not in plain
    assert plain.index("needle_a1") < plain.index("needle_b1") < plain.index("needle_a2")
    assert "to 3 results across 2 files; omitted 0 matches across 0 files" in plain
