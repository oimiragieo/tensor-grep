"""`tg find` (Wave 2b/2c, #189): the whole-repo hybrid semantic search command.

Mirrors the CliRunner-based isolation pattern in test_search_semantic_rerank.py /
test_semantic_search_flag.py -- every test explicitly monkeypatches the dense-leg (and, where
relevant, the late-leg) availability probes to a known state rather than depending on whatever the
real environment happens to have installed, so each assertion is isolated to the behavior under
test. No `semantic`/`rerank` extra or fetched model is required.

Fail-closed matrix under test (D3, fix-approach council must-fixes C1-C3):
- dense-leg extra absent -> visible BM25-only degrade, exit 0.
- a corrupt dense model (BackendExecutionError) -> clean `tg:` message, exit 2, never a traceback.
- a repo-walk deadline cutoff, a --max-repo-files cap, or the internal corpus-wide chunk cap all
  mean the ranked corpus was PARTIAL -> result_incomplete=true + exit 2 (never the exit-0 BM25-only
  degrade `--semantic`'s own corpus cap uses -- find has no regex pre-filter to rely on).
- no ranked matches on a complete scan -> exit 1.
- --max-tokens truncates the lowest-ranked matches first and never sets result_incomplete.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from typer.testing import CliRunner

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli.main import app
from tensor_grep.core.retrieval_late import LateReranker


class _FakeDenseModel:
    """A working dense-leg stand-in so the dense leg always contributes cleanly (no fallback
    reason of its own) -- mirrors test_search_semantic_rerank.py's identical fixture."""

    def encode(self, texts: list[str]) -> np.ndarray:
        return np.ones((len(texts), 4), dtype=np.float32)


class _QueryDimMismatchModel:
    """Encodes the CORPUS to dim 4 (so `DenseIndex(chunks, model)` CONSTRUCTION succeeds) but the
    QUERY string to dim 5, so `DenseIndex.query` raises `DenseUnavailableError` at QUERY time (the
    dim-mismatch shape check) -- from INSIDE `rank_chunks`, the F1 path distinct from the
    construction path the outer `try/except DenseUnavailableError` already guards. This is the exact
    fault the shipped `--semantic` sibling catches around its own `rerank_hybrid` call
    (cli/main.py:3970-3984); the regression test below proves `tg find` catches it too."""

    def __init__(self, query: str) -> None:
        self._query = query

    def encode(self, texts: list[str]) -> np.ndarray:
        # The single-text query batch -> wrong dim (5); every other batch (the corpus chunks) -> the
        # index's own dim (4). `_encode_matrix` still sees shape[0] == len(texts) for both, so only
        # the query-time dim-mismatch check fires -- never the malformed-shape check.
        if texts == [self._query]:
            return np.ones((1, 5), dtype=np.float32)
        return np.ones((len(texts), 4), dtype=np.float32)


def _stub_dense_unavailable(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (False, "semantic ranking unavailable: model2vec not installed -- test stub"),
    )


def _stub_dense_clean(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("tensor_grep.core.retrieval_dense.dense_available", lambda: (True, None))
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_dense_model", lambda _dir: _FakeDenseModel()
    )


def test_find_bm25_only_when_extra_absent_sets_rank_fallback_reason(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload.get("rank_fallback_reason") is not None
    assert "model2vec" in payload["rank_fallback_reason"]
    assert payload["total_matches"] >= 1


def test_find_dense_unavailable_at_query_degrades_to_bm25_exit_0(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """review blocker F1 regression: a `DenseUnavailableError` raised at QUERY time (a
    dim/shape mismatch from inside `rank_chunks`'s `DenseIndex.query`, NOT at construction --
    construction is already guarded) must degrade VISIBLY to BM25-only and exit 0, never escape
    as a raw traceback + exit 1. `DenseUnavailableError` subclasses `RuntimeError`, so before the
    F1 catch it was caught by neither the construction guard nor the command boundary (which
    catches only FileNotFoundError / BackendExecutionError) -- a Backend Fail-Closed Contract
    violation. Mirrors the shipped `--semantic` sibling's own F1 catch (cli/main.py:3970-3984)."""
    monkeypatch.setattr("tensor_grep.core.retrieval_dense.dense_available", lambda: (True, None))
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_dense_model",
        lambda _dir: _QueryDimMismatchModel(query="invoice"),
    )
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])

    # Degraded, NOT failed: a clean sys.exit(0), never a raw traceback and never exit 1.
    assert result.exit_code == 0, result.output
    assert result.exception is None, (
        f"query-time DenseUnavailableError escaped as a traceback: {result.exception!r}"
    )
    payload = json.loads(result.stdout)
    # Visible BM25-only degrade: the dim-mismatch reason is surfaced, and real matches still rank.
    assert payload.get("rank_fallback_reason") is not None
    assert "dim" in payload["rank_fallback_reason"].lower()
    assert payload["total_matches"] >= 1
    assert any(str(match["file"]).endswith("invoice.py") for match in payload["matches"])


def test_find_corrupt_model_raises_backend_execution_error_exit_2(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("tensor_grep.core.retrieval_dense.dense_available", lambda: (True, None))

    def _raise_corrupt(_dir: object) -> None:
        raise BackendExecutionError(
            "dense model at <dir> failed to load (corrupt or incompatible): boom"
        )

    monkeypatch.setattr("tensor_grep.core.retrieval_dense.load_dense_model", _raise_corrupt)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    return invoice_id\n", encoding="utf-8"
    )

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), (
        f"expected a clean sys.exit(2), got a raw traceback: {result.exception!r}"
    )
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "boom" in payload["detail"]


def test_find_corrupt_model_raises_backend_execution_error_exit_2_text_mode(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Text-mode variant: same clean `tg:`-prefixed message + exit 2, no traceback."""
    monkeypatch.setattr("tensor_grep.core.retrieval_dense.dense_available", lambda: (True, None))

    def _raise_corrupt(_dir: object) -> None:
        raise BackendExecutionError(
            "dense model at <dir> failed to load (corrupt or incompatible): boom"
        )

    monkeypatch.setattr("tensor_grep.core.retrieval_dense.load_dense_model", _raise_corrupt)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    return invoice_id\n", encoding="utf-8"
    )

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path)])

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), (
        f"expected a clean sys.exit(2), got a raw traceback: {result.exception!r}"
    )
    assert "tg: dense model at <dir> failed to load" in result.stderr


def test_find_deadline_truncation_sets_result_incomplete_and_exit_2(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "a.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
    # Force an ALREADY-EXPIRED deadline deterministically: any real time.monotonic() call
    # downstream is >= 0.0, tripping the walk's deadline check on its very first iteration
    # without racing the real wall clock (anti-hang-test-protocol: dependency injection over
    # real-time racing).
    monkeypatch.setattr(
        "tensor_grep.cli.repo_map._deadline_monotonic_from_seconds", lambda _seconds: 0.0
    )

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--deadline", "5", "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert "deadline" in (payload.get("incomplete_reason") or "").lower()
    # Independent-gate fold-in (#276 slice 1 review): a walk-deadline cause classifies as
    # "deadline" -- fixable by raising --deadline, unlike an unreadable-path cause.
    assert payload.get("incomplete_reason_class") == "deadline"


def test_find_max_repo_files_cap_partial_exit_2(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    for i in range(5):
        (tmp_path / f"f{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["find", "fn", str(tmp_path), "--max-repo-files", "2", "--json"]
    )

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert "max-repo-files" in (payload.get("incomplete_reason") or "")
    # Independent-gate fold-in (#276 slice 1 review): a --max-repo-files cap classifies as
    # "scan_limit" -- fixable by raising the cap, unlike an unreadable-path cause.
    assert payload.get("incomplete_reason_class") == "scan_limit"


def test_find_exact_max_repo_files_is_complete(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    for i in range(2):
        (tmp_path / f"f{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["find", "fn", str(tmp_path), "--max-repo-files", "2", "--json"]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is not True
    assert payload.get("incomplete_reason_class") is None


def test_find_chunk_cap_partial_exit_2(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """C2: the corpus-wide chunk cap trip is PARTIAL COVERAGE (no regex pre-filter narrowed the
    corpus first, unlike `--semantic`) -> result_incomplete + exit 2, never the exit-0 BM25-only
    degrade `--semantic`'s own corpus cap uses."""
    _stub_dense_unavailable(monkeypatch)
    monkeypatch.setattr("tensor_grep.cli.main._FIND_CORPUS_CHUNK_CAP", 1)
    for i in range(3):
        body = "\n".join(f"    x{j} = {j}" for j in range(60))
        (tmp_path / f"f{i}.py").write_text(f"def fn_{i}():\n{body}\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert "chunk cap" in (payload.get("incomplete_reason") or "")
    # Independent-gate fold-in (#276 slice 1 review): the corpus-wide chunk cap is a bounded-
    # size cap in the same spirit as --max-repo-files -- classifies "scan_limit" too.
    assert payload.get("incomplete_reason_class") == "scan_limit"


def test_find_per_file_chunk_error_omits_incomplete_reason_class(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Independent-gate BLOCKING 3 fold-in: a per-file `chunk_file` RuntimeError (unrelated to
    scan-limit/deadline) does NOT cleanly map onto the closed vocabulary. When it's the ONLY
    incomplete cause, `incomplete_reason_class` must be OMITTED entirely (never `null`) rather
    than guessed -- json_fmt only adds the key when `SearchResult.incomplete_reason_class` is
    not None."""
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "a.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def fn2():\n    return 1\n", encoding="utf-8")

    import tensor_grep.core.retrieval_chunker as retrieval_chunker_mod

    real_chunk_file = retrieval_chunker_mod.chunk_file
    call_count = 0

    def _flaky_chunk_file(path):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("simulated per-file chunk failure")
        return real_chunk_file(path)

    # `find`'s builder does `from tensor_grep.core.retrieval_chunker import chunk_file` as a
    # FUNCTION-LOCAL import, re-binding fresh on every call -- patch the source module's
    # attribute (not a `cli.main` module-level name, which doesn't exist for this symbol) so
    # the local import picks up the fake.
    monkeypatch.setattr(retrieval_chunker_mod, "chunk_file", _flaky_chunk_file)

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert "skipped" in (payload.get("incomplete_reason") or "")
    assert "incomplete_reason_class" not in payload


def _deny_scandir_for(monkeypatch, denied_dir: Path) -> None:
    """Make `os.scandir(denied_dir)` raise PermissionError, everything else untouched.

    Deliberately NOT a real `chmod`/ACL fixture. Task #281 burned a probe on exactly that: the
    real ACL command silently failed to apply and the "hostile" arm was a perfectly readable
    directory, so the test would have declared a real defect ABSENT. A monkeypatched raise cannot
    silently no-op -- if the patch does not fire, no unreadable signal exists and the assertions
    below fail loudly. (Oracle family Form 6, AGENTS.md.)
    """
    import os as _os

    real_scandir = _os.scandir
    target = str(denied_dir.resolve())

    def _fake_scandir(path=".", *args, **kwargs):
        if str(Path(path).resolve()) == target:
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(_os, "scandir", _fake_scandir)


def test_find_reports_unreadable_subtree_instead_of_silently_skipping_it(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Task #284: `tg find` walked with `_iter_repo_files` but never passed `unreadable_hit=`, so
    a permission-denied subtree vanished from the ranked corpus with NO signal -- exit 0, no
    `result_incomplete`, no class. The surrounding code classified find's OTHER causes correctly,
    which made the omission read as coverage that did not exist.

    Asserts the OUTCOME (exit code + envelope), never that the parameter is passed: #744's argv
    tests were all green while the fix did nothing.
    """
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "visible.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
    denied = tmp_path / "denied"
    denied.mkdir()
    (denied / "hidden.py").write_text("def fn():\n    return 2\n", encoding="utf-8")

    _deny_scandir_for(monkeypatch, denied)
    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert payload.get("incomplete_reason_class") == "unreadable_path"
    reason = payload.get("incomplete_reason") or ""
    assert "unreadable" in reason
    # The remediation must NOT be budget-shaped: no amount of --max-repo-files makes an
    # unreadable path readable, and saying so is the whole point of a distinct class.
    assert "More budget will not fix this" in reason


def test_find_complete_scan_is_the_control_arm_for_the_unreadable_case(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Control arm for the test above -- the same corpus with NO denied directory must report a
    COMPLETE scan. Without this, the unreadable assertion could pass for an unrelated reason (any
    other incomplete cause would also set `result_incomplete`), and a check that passes in both
    arms is not verification.
    """
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "visible.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
    readable = tmp_path / "denied"
    readable.mkdir()
    (readable / "hidden.py").write_text("def fn():\n    return 2\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is not True
    assert "incomplete_reason_class" not in payload


def test_find_unreadable_subtree_outranks_budget_limits(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
    (src / "b.py").write_text("def fn():\n    return 2\n", encoding="utf-8")
    denied = src / "app"
    denied.mkdir()
    (denied / "hidden.py").write_text("def fn():\n    return 3\n", encoding="utf-8")

    # Negative control: --max-repo-files alone reports scan_limit.
    cap_only = CliRunner().invoke(
        app, ["find", "fn", str(tmp_path), "--max-repo-files", "1", "--json"]
    )
    assert cap_only.exit_code == 2, cap_only.output
    cap_payload = json.loads(cap_only.stdout)
    assert cap_payload.get("result_incomplete") is True
    assert cap_payload.get("incomplete_reason_class") == "scan_limit"

    # Co-occurring unreadable subtree + --max-repo-files must classify unreadable_path.
    _deny_scandir_for(monkeypatch, denied)
    both = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--max-repo-files", "1", "--json"])
    assert both.exit_code == 2, both.output
    both_payload = json.loads(both.stdout)
    assert both_payload.get("result_incomplete") is True
    assert both_payload.get("incomplete_reason_class") == "unreadable_path"
    reason = both_payload.get("incomplete_reason") or ""
    assert "unreadable" in reason
    assert "--max-repo-files=1" in reason

    # Also when walk deadline hits alongside unreadable subtree, unreadable_path still wins.
    from tensor_grep.cli import repo_map

    orig_iter = repo_map._iter_repo_files

    def _deadline_and_unreadable(
        root, *, max_files, deadline_monotonic=None, deadline_hit=None, unreadable_hit=None
    ):
        if deadline_hit is not None:
            deadline_hit.hit = True
        if unreadable_hit is not None:
            unreadable_hit.record(denied)
        return orig_iter(root, max_files=max_files)[:1]

    monkeypatch.setattr(repo_map, "_iter_repo_files", _deadline_and_unreadable)
    deadline_and_denied = CliRunner().invoke(
        app, ["find", "fn", str(tmp_path), "--deadline", "5", "--json"]
    )
    assert deadline_and_denied.exit_code == 2, deadline_and_denied.output
    dl_payload = json.loads(deadline_and_denied.stdout)
    assert dl_payload.get("result_incomplete") is True
    assert dl_payload.get("incomplete_reason_class") == "unreadable_path"


def test_find_no_results_exit_1(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "a.py").write_text("def completely_unrelated():\n    return 1\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["find", "zzqzxvvvqqqnonexistentgibberish", str(tmp_path), "--json"]
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["total_matches"] == 0
    assert not payload.get("result_incomplete")


def test_find_json_envelope_fields(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["total_matches"] >= 1
    assert isinstance(payload["matches"], list)
    match = payload["matches"][0]
    assert match["file"].endswith("invoice.py")
    assert isinstance(match["line"], int) and match["line"] >= 1
    assert isinstance(match["text"], str)
    assert payload.get("rank_fallback_reason")  # dense-unavailable stub set this
    assert payload.get("result_incomplete") is not True


def test_find_budget_truncates_lowest_ranked_first(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "strong.py").write_text(
        "def invoice_invoice_invoice():\n    invoice = 1\n    return invoice\n", encoding="utf-8"
    )
    (tmp_path / "medium.py").write_text(
        "def process(invoice):\n    return invoice\n", encoding="utf-8"
    )
    (tmp_path / "weak.py").write_text(
        "# an invoice is mentioned here only once\nx = 1\n", encoding="utf-8"
    )

    unbounded = CliRunner().invoke(
        app, ["find", "invoice", str(tmp_path), "--json", "--max-tokens", "0"]
    )
    assert unbounded.exit_code == 0, unbounded.output
    unbounded_files = [m["file"] for m in json.loads(unbounded.stdout)["matches"]]
    assert len(unbounded_files) >= 2, "expected the corpus to yield more than one ranked match"

    budgeted = CliRunner().invoke(
        app, ["find", "invoice", str(tmp_path), "--json", "--max-tokens", "1"]
    )
    assert budgeted.exit_code == 0, budgeted.output
    budgeted_files = [m["file"] for m in json.loads(budgeted.stdout)["matches"]]

    assert len(budgeted_files) == 1, "a 1-token budget must floor at exactly the top match"
    assert budgeted_files[0] == unbounded_files[0], (
        "the budget must drop the LOWEST-ranked matches first, keeping the top match"
    )


def test_find_late_head_only_when_env_set(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Mirrors test_search_semantic_rerank.py's test_rerank_env_off_is_noop: with
    TG_LATE_RERANK unset (the default), the late stage must never even be PROBED."""
    monkeypatch.delenv("TG_LATE_RERANK", raising=False)
    _stub_dense_clean(monkeypatch)
    (tmp_path / "dense.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )
    (tmp_path / "sparse.py").write_text("# one passing invoice mention\nx = 1\n", encoding="utf-8")

    def _must_not_be_called() -> tuple[bool, str | None]:
        raise AssertionError("late_available() must not be called when TG_LATE_RERANK is unset")

    monkeypatch.setattr("tensor_grep.core.retrieval_late.late_available", _must_not_be_called)

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])

    assert result.exception is None, f"late_available() was called: {result.exception!r}"
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload.get("rank_fallback_reason") is None


def test_find_late_head_runs_when_env_set(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The flip side: TG_LATE_RERANK=1 DOES run the late stage, observably reordering.

    THIS TEST USED TO ASSERT NOTHING. Its three assertions were `exit_code == 0`, a non-empty
    `matches` list, and `result.exception is None` -- and ALL THREE hold with `TG_LATE_RERANK`
    unset, so it passed identically in both arms while its docstring claimed "observably
    reordering". A comment claiming a property is not a check of that property, and this is the
    exact shape `AGENTS.md`'s oracle family names: ask what the check would show if the thing were
    broken, and if the answer is "the same", it is not verification.

    The fixture was already capable of discriminating -- `_prefer_sparse_encode` deliberately
    INVERTS the ranking, scoring `sparse.py` (one incidental mention) above `dense.py` (the real
    definition). Nothing was missing but the assertion. Measured, both arms, same fixture:

        TG_LATE_RERANK=1   ['sparse.py', 'dense.py']    <- the reranker moved it
        env unset          ['dense.py', 'sparse.py']    <- RRF order, untouched

    So ordering is the observable, and it is the ONLY one here that separates the arms.
    """
    monkeypatch.setenv("TG_LATE_RERANK", "1")
    _stub_dense_clean(monkeypatch)
    (tmp_path / "dense.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )
    (tmp_path / "sparse.py").write_text("# one passing invoice mention\nx = 1\n", encoding="utf-8")
    monkeypatch.setattr("tensor_grep.core.retrieval_late.late_available", lambda: (True, None))

    def _prefer_sparse_encode(text: str) -> np.ndarray:
        if text == "invoice" or "passing invoice mention" in text:
            return np.array([[1.0, 0.0]], dtype=np.float32)
        return np.array([[0.0, 1.0]], dtype=np.float32)

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_late.load_late_reranker",
        lambda *a, **kw: LateReranker(encode=_prefer_sparse_encode),
    )

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["matches"], "expected at least one ranked match"
    assert result.exception is None

    # THE ASSERTION THAT ACTUALLY DISCRIMINATES. `_prefer_sparse_encode` scores `sparse.py` above
    # `dense.py`, which is the OPPOSITE of the RRF order the earlier stages produce. If the late
    # stage did not run, `dense.py` leads and this fails -- verified by running the arm.
    order = [Path(match["file"]).name for match in payload["matches"]]
    assert order[0] == "sparse.py", (
        "the late rerank stage did not reorder. The stub reranker deliberately prefers "
        f"sparse.py, so an RRF-ordered result (dense.py first) means the stage was skipped. "
        f"Observed order: {order}"
    )


def test_find_output_is_ascii(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_dense_unavailable(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    return invoice_id\n", encoding="utf-8"
    )

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert result.stdout.isascii()
    assert result.stderr.isascii()


def _spy_on_rank_chunks(monkeypatch) -> list[float]:  # type: ignore[no-untyped-def]
    """Wrap the REAL `rank_chunks` (reranker.py) so every call's `dense_weight` kwarg is recorded
    before delegating -- `_execute_find` imports `rank_chunks` via a LOCAL
    `from tensor_grep.core.reranker import rank_chunks` at call time (main.py), so the module
    attribute on `tensor_grep.core.reranker` (not `tensor_grep.cli.main`) is the correct monkeypatch
    target: the local import re-resolves the name from that module's namespace on every call."""
    from tensor_grep.core import reranker as reranker_module

    real_rank_chunks = reranker_module.rank_chunks
    captured: list[float] = []

    def _spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(kwargs.get("dense_weight", 1.0))
        return real_rank_chunks(*args, **kwargs)

    monkeypatch.setattr(reranker_module, "rank_chunks", _spy)
    return captured


def test_find_dense_weight_default_is_adaptive_end_to_end(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """#191 (the default flip): with TG_FIND_DENSE_WEIGHT UNSET -- today's production env, and the
    ONLY thing this PR changes -- a genuinely multi-word NL query must now thread the
    ledger-validated ADAPTIVE weight (5.0, `tg_find_review_ledger.md` DENSE-WEIGHT SWEEP: 1:5
    bm25:dense -> +0.1419 ndcg@10, recall 0.55->0.80, zero per-category regression) into
    `rank_chunks`, not the old inert 1.0 no-op. A single-token query must stay at the protected
    1.0 -- the whitespace gate applies to the new adaptive default exactly as it does to an
    explicit env override (see `test_find_dense_weight_adaptive_nl_vs_literal` below).

    Was RED before the flip: `_execute_find` used to call `rank_chunks(dense_weight=1.0)`
    unconditionally when the env was unset, regardless of query shape. This is the end-to-end
    proof the flip actually reaches the real call chain, not just the helper in isolation -- see
    `test_find_dense_weight_default_protects_literal_identifiers` for the direct-call companion."""
    monkeypatch.delenv("TG_FIND_DENSE_WEIGHT", raising=False)
    _stub_dense_clean(monkeypatch)
    captured = _spy_on_rank_chunks(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    # A multi-word (>1 whitespace-separated word) query -- the adaptive rule's NL branch.
    nl_result = CliRunner().invoke(
        app, ["find", "invoice processing helper", str(tmp_path), "--json"]
    )
    assert nl_result.exit_code == 0, nl_result.output
    assert captured, "rank_chunks was never called"
    assert captured[-1] == 5.0, (
        f"env-unset multi-word query must now get the adaptive weight, got {captured}"
    )

    # A single whitespace-free token must stay at the protected no-op weight, env-unset or not.
    literal_result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])
    assert literal_result.exit_code == 0, literal_result.output
    assert captured[-1] == 1.0, (
        f"env-unset single-token query must stay at the protected 1.0, got {captured}"
    )


def test_find_dense_weight_default_protects_literal_identifiers(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """#191 (the default flip), direct-call companion to the end-to-end test above: pins the
    ADAPTIVE-by-default behavior at the `_find_dense_weight` helper level, across the real
    dogfood-caught identifier shapes (`tg_find_review_ledger.md` REAL-REPO DOGFOOD) -- with
    TG_FIND_DENSE_WEIGHT UNSET, every one of these single-token, multi-morpheme identifiers must
    still resolve to the protected 1.0 (the whitespace gate does not care whether the weight it is
    guarding came from an explicit env override or the new adaptive default), while genuinely
    multi-word NL queries resolve to the adaptive 5.0. Mirrors
    `test_find_dense_weight_multimorpheme_identifier_protected`'s identifier list, env UNSET
    instead of env=5.0."""
    from tensor_grep.cli.main import _find_dense_weight

    monkeypatch.delenv("TG_FIND_DENSE_WEIGHT", raising=False)

    protected_identifiers = [
        "mint_access_token",  # snake_case, 3 morphemes
        "getUserName",  # camelCase, 3 morphemes
        "_confine_mcp_path",  # leading underscore, 3 morphemes
        "BackendExecutionError",  # PascalCase, 3 morphemes
        "reciprocal_rank_fusion",  # 3 morphemes
        "_iter_repo_files",  # 3 morphemes
        "rank_chunks",  # 2 morphemes (the ONE the old rule happened to protect)
    ]
    for identifier in protected_identifiers:
        assert _find_dense_weight(identifier) == 1.0, (
            f"single-token identifier {identifier!r} must stay at 1.0 under the adaptive default, "
            "not just under an explicit env override"
        )

    # Genuinely multi-word NL queries get the adaptive default instead of the old inert 1.0.
    assert _find_dense_weight("how does the retry backoff work") == 5.0
    assert _find_dense_weight("borrow a connection out of a shared pool") == 5.0
    assert _find_dense_weight("verify login credentials") == 5.0
    # Boundary: even a bare 2-word phrase is multi-word -> adaptive (whitespace, not word length).
    assert _find_dense_weight("shared pool") == 5.0


def test_find_dense_weight_adaptive_nl_vs_literal(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """TG_FIND_DENSE_WEIGHT=5.0 (#189, ledger DENSE-WEIGHT SWEEP): a multi-word/NL query (>1
    whitespace-separated word) gets the boosted dense_weight; a single-token identifier/literal
    query is protected at 1.0 -- the adaptive rule's whole point (the golden-set sweep's canary,
    `vm-behavior-10`, showed dense-only regresses a short lexical-overlap query, hence NOT a blind
    flip).

    The literal probe here is a DESCRIPTIVE, multi-morpheme identifier (`create_invoice_record` ->
    3 `split_terms` morphemes) on purpose: the dogfood finding (#191) was that the prior
    `split_terms(query) > 2` classifier wrongly boosted exactly this shape. A single-token
    identifier must stay at 1.0 no matter how many morphemes it splits into."""
    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "5.0")
    _stub_dense_clean(monkeypatch)
    captured = _spy_on_rank_chunks(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def create_invoice_record(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    nl_result = CliRunner().invoke(
        app, ["find", "invoice processing helper text", str(tmp_path), "--json"]
    )
    assert nl_result.exit_code == 0, nl_result.output
    assert captured[-1] == 5.0, f"multi-word query must get the boosted weight, got {captured}"

    # `create_invoice_record` is ONE whitespace-free token but THREE split_terms morphemes -- the
    # exact shape the old morpheme-count classifier leaked to the dense boost. It must stay at 1.0.
    literal_result = CliRunner().invoke(
        app, ["find", "create_invoice_record", str(tmp_path), "--json"]
    )
    assert literal_result.exit_code == 0, literal_result.output
    assert captured[-1] == 1.0, (
        f"a single-token multi-morpheme identifier must stay at 1.0, got {captured}"
    )


def test_find_dense_weight_multimorpheme_identifier_protected(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Dogfood finding (#191): the NL-vs-literal classifier gates on WHITESPACE-separated word
    count, NOT `split_terms` morpheme count. `split_terms` splits snake_case/camelCase into
    morphemes, so a descriptive single-token identifier splits into 3+ morphemes -- the prior
    `split_terms(query) > 2` floor misclassified all of these as NL and boosted the dense leg,
    exactly backwards for a literal-identifier lookup where BM25 is the strong leg (a real-repo
    dogfood on tensor-grep's own src leaked 5 of 6 such queries). Direct-import-and-call, mirroring
    `test_reranker.py`'s `_rank_corpus_chunk_cap` malformed-override pattern, so it pins the
    classifier itself independent of any corpus.

    Every identifier below is ONE whitespace-free token (so protected at 1.0) but >=2 `split_terms`
    morphemes (so the OLD classifier would have wrongly returned the env's 5.0)."""
    from tensor_grep.cli.main import _find_dense_weight

    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "5.0")

    # Single-token, multi-morpheme identifiers -- the dogfood's own examples plus this repo's own
    # symbols. Each MUST route to the protected 1.0, never the boosted 5.0.
    protected_identifiers = [
        "mint_access_token",  # snake_case, 3 morphemes
        "getUserName",  # camelCase, 3 morphemes
        "_confine_mcp_path",  # leading underscore, 3 morphemes
        "BackendExecutionError",  # PascalCase, 3 morphemes
        "reciprocal_rank_fusion",  # 3 morphemes
        "_iter_repo_files",  # 3 morphemes
        "rank_chunks",  # 2 morphemes (the ONE the old rule happened to protect)
    ]
    for identifier in protected_identifiers:
        assert _find_dense_weight(identifier) == 1.0, (
            f"single-token identifier {identifier!r} must stay at 1.0 (was leaked to the dense "
            "boost by the old split_terms>2 morpheme classifier)"
        )

    # A genuinely multi-word (whitespace-separated) query is still NL and still gets the env value.
    assert _find_dense_weight("borrow a connection out of a shared pool") == 5.0
    assert _find_dense_weight("verify login credentials") == 5.0
    # Boundary: even a bare 2-word phrase is multi-word -> boosted (whitespace, not word length).
    assert _find_dense_weight("shared pool") == 5.0


def test_find_dense_weight_explicit_env_override_wins_over_adaptive_default(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """#191 flip-safety pin: an explicit TG_FIND_DENSE_WEIGHT env value always wins over the new
    adaptive default -- the flip only changes what happens when the env is ABSENT, never when an
    operator has set one. `=1.0` is the explicit opt-out (must NOT be silently upgraded to the
    adaptive 5.0 just because 1.0 also happens to be the literal-path fallback); `=3.0` is an
    arbitrary explicit override distinct from both 1.0 and the adaptive 5.0, proving the env value
    itself is threaded through rather than clobbered by the new default. The whitespace gate still
    protects single-token identifiers under an explicit override, unchanged from before the flip
    (see test_find_dense_weight_multimorpheme_identifier_protected above)."""
    from tensor_grep.cli.main import _find_dense_weight

    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "1.0")
    assert _find_dense_weight("invoice processing helper") == 1.0, (
        "an explicit TG_FIND_DENSE_WEIGHT=1.0 opt-out must be honored, not upgraded to adaptive"
    )
    assert _find_dense_weight("_confine_mcp_path") == 1.0

    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "3.0")
    assert _find_dense_weight("invoice processing helper") == 3.0, (
        "an explicit TG_FIND_DENSE_WEIGHT=3.0 override must win over the adaptive default"
    )
    assert _find_dense_weight("_confine_mcp_path") == 1.0, (
        "the whitespace gate must still protect a single-token identifier under an explicit override"
    )


def test_find_dense_weight_nonfinite_env_clamps_to_adaptive_default(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Flip-prep NIT 1 (tg_find_review_ledger.md FLIP-PREP) + review rank-lens must-fix 2
    (2026-07-16): `float("nan")` / `float("inf")` / `float("-inf")` all PARSE without raising
    `ValueError`, so the `except ValueError` guard alone never rejected them -- and plain
    ValueError-triggering garbage (`"banana"`, `"12abc"`) hits the OTHER branch. Pre-#191 both
    branches clamped to the inert 1.0. POST-#191 must-fix 2, a malformed/non-finite override is
    instead treated EXACTLY like an unset env var: it now resolves to the SAME adaptive default a
    multi-word query would get anyway, so a typo'd `TG_FIND_DENSE_WEIGHT` value never silently
    opts an operator OUT of the improved default. The finiteness guard itself is NOT weakened: a
    non-finite value still never reaches `rank_chunks(dense_weight=...)` -- `weights=[1.0, nan]`
    would otherwise build a degenerate list for `reciprocal_rank_fusion`'s sort; it now clamps to
    5.0 instead of 1.0. Mirrors
    `test_reranker.py::test_rank_corpus_chunk_cap_non_positive_or_malformed_env_falls_back_to_default`'s
    direct-import-and-call pattern for a malformed-override guard. A multi-word (>1
    whitespace-separated word) query is used so the adaptive branch is actually reached; a
    single-token query is also checked to prove the whitespace gate still protects literals even
    under a malformed override (see test_find_dense_weight_multimorpheme_identifier_protected for
    the SET-to-a-valid-value sibling of this protection)."""
    from tensor_grep.cli.main import _find_dense_weight

    bad_values = (
        "nan",
        "-nan",
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        "-Infinity",
        "banana",
        "12abc",
    )
    for bad_value in bad_values:
        monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", bad_value)
        weight = _find_dense_weight("invoice processing helper")
        assert weight == 5.0, (
            f"malformed/non-finite env value {bad_value!r} must now resolve to the adaptive "
            f"default (treated like unset), got {weight!r}"
        )
        literal_weight = _find_dense_weight("_confine_mcp_path")
        assert literal_weight == 1.0, (
            f"a single-token identifier must stay protected at 1.0 even under a malformed env "
            f"value {bad_value!r}, got {literal_weight!r}"
        )


def test_find_dense_weight_default_boosts_two_word_lexical_canary(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """review must-fix 1 (2026-07-16): the whitespace gate is purely structural, so a
    2-word LEXICAL phrase (not natural language) is indistinguishable from a 2-word NL phrase and
    ALSO receives the adaptive boost when TG_FIND_DENSE_WEIGHT is unset. The 1:5 sweep is 100% NL
    queries and the literal/identifier3 golden slices are single-token by construction, so this
    exact shape (a short literal CODE phrase) is UNMEASURED by either. This canary is a
    VISIBILITY/regression-catch test, not a new classifier: it documents and pins the current,
    intentional behavior so a future change to the gate is a conscious decision, not a silent
    drift. `TG_FIND_DENSE_WEIGHT=1.0` remains the escape hatch for an operator who hits a
    regression on a precise 2-word literal search; `potion-code-16M` is a CODE-domain embedding
    model, which makes boosting a 2-word code fragment defensible too, not just prose NL."""
    from tensor_grep.cli.main import _find_dense_weight

    monkeypatch.delenv("TG_FIND_DENSE_WEIGHT", raising=False)

    for lexical_query in ("return None", "TODO fixme"):
        assert _find_dense_weight(lexical_query) == 5.0, (
            f"a 2-word lexical query {lexical_query!r} is expected to receive the adaptive boost "
            "under the whitespace gate (documented scope, not a bug) -- if this now fails, the "
            "gate's shape changed and the PR body / docstring KNOWN SCOPE note need updating too"
        )


def test_find_dense_weight_nonfinite_env_never_reaches_rank_chunks(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """End-to-end companion to the unit test above: proves the clamp holds through the FULL `tg
    find` call chain, not just the helper in isolation -- `rank_chunks` must never observe a
    non-finite `dense_weight` kwarg for a real invocation, which is the actual danger (a degenerate
    `weights=[1.0, nan]` reaching `reciprocal_rank_fusion`'s sort). Post-#191 must-fix 2, a
    non-finite env value resolves to the ADAPTIVE default (5.0) for this multi-word query, treated
    exactly like an unset env var -- not the old inert 1.0."""
    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "nan")
    _stub_dense_clean(monkeypatch)
    captured = _spy_on_rank_chunks(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        app, ["find", "invoice processing helper text", str(tmp_path), "--json"]
    )

    assert result.exit_code == 0, result.output
    assert captured, "rank_chunks was never called"
    assert all(weight == 5.0 for weight in captured), (
        f"expected dense_weight=5.0 (adaptive, treated like unset) for every call with a "
        f"non-finite env value, got {captured}"
    )


def test_find_dense_weight_negative_env_clamps_to_adaptive_default(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Negative TG_FIND_DENSE_WEIGHT values must fall back to the adaptive default like unset
    instead of reaching reciprocal_rank_fusion() (which rejects negative weights with ValueError).
    Zero and positive finite values remain honored."""
    from tensor_grep.cli.main import _find_dense_weight

    for neg_value in ("-1", "-0.01", "-5.0"):
        monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", neg_value)
        assert _find_dense_weight("invoice processing helper") == 5.0
        assert _find_dense_weight("_confine_mcp_path") == 1.0

    # Positive controls: 0.0 and positive finite overrides are accepted.
    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "0.0")
    assert _find_dense_weight("invoice processing helper") == 0.0
    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "2.5")
    assert _find_dense_weight("invoice processing helper") == 2.5

    # End-to-end multi-word + dense invocation through the real rank_chunks -> reciprocal_rank_fusion.
    monkeypatch.setenv("TG_FIND_DENSE_WEIGHT", "-1")
    _stub_dense_clean(monkeypatch)
    captured = _spy_on_rank_chunks(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        app, ["find", "invoice processing helper text", str(tmp_path), "--json"]
    )

    assert result.exit_code == 0, result.output
    assert captured, "rank_chunks was never called"
    assert all(weight == 5.0 for weight in captured), captured


# --- Accuracy-leg regression fix : query-adaptive `combine` routing --
# max-combine REGRESSES single-token literal/identifier queries (benchmarks/datasets/
# literal_golden.jsonl: sum=1.0 exact vs max=0.9631, -0.0369 ndcg@10) because a literal query's
# true answer is often independently ranked #1 by BOTH bm25 and dense -- sum's per-leg-agreement
# bonus is exactly the signal max discards. `tg find` now routes combine="sum" for a single
# whitespace-free token (recovering the exact pre-max-flip behavior) and combine="max" for
# genuinely multi-word NL (keeping the +62.6% win), on the SAME whitespace predicate
# `_find_dense_weight` already uses for its own knob.


def _spy_on_rank_chunks_combine(monkeypatch) -> list[str]:  # type: ignore[no-untyped-def]
    """Sibling of `_spy_on_rank_chunks` above that records the `combine` kwarg instead of
    `dense_weight` -- same monkeypatch target/rationale (`rank_chunks` is imported LOCALLY inside
    `_execute_find`, so the module attribute on `tensor_grep.core.reranker` is what must be
    patched). Kept as a SEPARATE spy rather than extending the existing one so every pre-existing
    test asserting `captured[-1] == <float>` on the dense_weight spy is untouched."""
    from tensor_grep.core import reranker as reranker_module

    real_rank_chunks = reranker_module.rank_chunks
    captured: list[str] = []

    def _spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(kwargs.get("combine", "max"))
        return real_rank_chunks(*args, **kwargs)

    monkeypatch.setattr(reranker_module, "rank_chunks", _spy)
    return captured


def test_find_combine_mode_helper() -> None:
    """Direct-call companion: pins `_find_combine_mode`'s routing decision across the SAME
    identifier shapes `test_find_dense_weight_default_protects_literal_identifiers` already proves
    stay at `dense_weight=1.0` -- the two query-adaptive knobs share one predicate
    (`_find_is_single_token_query`) so they can never disagree on what counts as literal."""
    from tensor_grep.cli.main import _find_combine_mode

    protected_identifiers = [
        "mint_access_token",
        "getUserName",
        "_confine_mcp_path",
        "BackendExecutionError",
        "reciprocal_rank_fusion",
        "_iter_repo_files",
        "rank_chunks",
    ]
    for identifier in protected_identifiers:
        assert _find_combine_mode(identifier) == "sum", (
            f"single-token identifier {identifier!r} must route to combine='sum', recovering "
            "the literal_golden.jsonl regression"
        )

    for nl_query in (
        "how does the retry backoff work",
        "borrow a connection out of a shared pool",
        "verify login credentials",
        "shared pool",  # boundary: even a bare 2-word phrase is multi-word -> max
    ):
        assert _find_combine_mode(nl_query) == "max", (
            f"multi-word query {nl_query!r} must keep combine='max' (the +62.6% ndcg@10 win)"
        )


def test_find_combine_mode_routes_single_token_to_sum_multiword_to_max_end_to_end(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """End-to-end companion: proves the routing decision reaches the real `rank_chunks` call
    inside the full `tg find` CLI invocation, not just the helper in isolation -- mirrors
    `test_find_dense_weight_default_is_adaptive_end_to_end`'s shape exactly, for `combine` instead
    of `dense_weight`. Was RED before this fix: `_execute_find` used to call `rank_chunks(...)`
    with no `combine` kwarg at all (implicit default "max"), regardless of query shape."""
    monkeypatch.delenv("TG_FIND_DENSE_WEIGHT", raising=False)
    _stub_dense_clean(monkeypatch)
    captured = _spy_on_rank_chunks_combine(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    literal_result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])
    assert literal_result.exit_code == 0, literal_result.output
    assert captured, "rank_chunks was never called"
    assert captured[-1] == "sum", f"single-token query must route to combine='sum', got {captured}"

    nl_result = CliRunner().invoke(
        app, ["find", "invoice processing helper", str(tmp_path), "--json"]
    )
    assert nl_result.exit_code == 0, nl_result.output
    assert captured[-1] == "max", f"multi-word NL query must keep combine='max', got {captured}"


def test_find_combine_mode_dense_unavailable_retry_also_routes(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The F1 BM25-only retry path (a query-time DenseUnavailableError degrade, main.py's second
    `rank_chunks` call site) must ALSO pass `combine=_find_combine_mode(query)`, not silently fall
    back to the implicit "max" default -- mirrors the existing dense_weight retry coverage. Does
    not assert an exact call count (CliRunner/Typer plumbing may invoke the command's underlying
    callback more than the minimal primary+retry pair) -- the invariant that matters is that EVERY
    call along the way, however many there are, routes this single-token query the same way."""
    from tensor_grep.core.retrieval_dense import DenseUnavailableError

    monkeypatch.delenv("TG_FIND_DENSE_WEIGHT", raising=False)
    _stub_dense_clean(monkeypatch)
    (tmp_path / "invoice.py").write_text(
        "def make_invoice(invoice_id):\n    invoice = invoice_id\n    return invoice\n",
        encoding="utf-8",
    )

    from tensor_grep.core import reranker as reranker_module

    real_rank_chunks = reranker_module.rank_chunks
    captured: list[str] = []
    dense_leg_calls: list[bool] = []

    def _raise_once_per_dense_leg_call(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(kwargs.get("combine", "max"))
        # Raise only the FIRST time a real dense leg is attached (the primary call for THIS
        # query) -- a retry call always passes dense_index=None, so it is never re-raised into an
        # infinite loop regardless of how many times the surrounding CLI plumbing invokes this.
        has_dense = kwargs.get("dense_index") is not None
        dense_leg_calls.append(has_dense)
        if has_dense and dense_leg_calls.count(True) == 1:
            raise DenseUnavailableError("query-time dim mismatch")
        return real_rank_chunks(*args, **kwargs)

    monkeypatch.setattr(reranker_module, "rank_chunks", _raise_once_per_dense_leg_call)

    result = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])

    assert result.exit_code == 0, result.output
    assert len(captured) >= 2, (
        f"expected at least a primary call + a BM25-only retry, got {captured}"
    )
    assert all(c == "sum" for c in captured), (
        f"every rank_chunks call along the retry path must route this single-token query to "
        f"combine='sum', got {captured}"
    )
