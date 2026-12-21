from __future__ import annotations

import json
import os
from pathlib import Path

from typer.testing import CliRunner

from tensor_grep.cli.freshness import check_freshness, render_freshness_text
from tensor_grep.cli.main import app
from tensor_grep.cli.unified_cache import (
    MANIFEST_REL_PATH,
    build_source_address_contract,
    update_view_states,
)


def _seed_unified_cache(root: Path, files: list[Path]) -> str:
    import sqlite3

    for rel in (
        Path(".tg_cache") / "symbols_v1" / "metadata.sqlite3",
        Path(".tg_cache") / "graph_v1" / "incremental_edges.sqlite3",
    ):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(target)
        if rel.parts[1] == "symbols_v1":
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS entries (key TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    receipt TEXT NOT NULL, generation INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS generations (id INTEGER PRIMARY KEY, scope TEXT NOT NULL,
                    merkle TEXT NOT NULL, complete INTEGER NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS files (scope TEXT NOT NULL, path TEXT NOT NULL,
                    content TEXT NOT NULL, entry_key TEXT NOT NULL, generation INTEGER NOT NULL,
                    PRIMARY KEY(scope,path));
                PRAGMA user_version=1;
                """
            )
        else:
            conn.execute("CREATE TABLE IF NOT EXISTS _seed(x INT)")
        conn.close()
    merkle_root, source_address = build_source_address_contract(root, files)
    assert update_view_states(
        root,
        merkle_root,
        {"symbols_v1": (True, 1), "graph_v1": (True, 1)},
        source_address=source_address,
    )
    return merkle_root


def test_freshness_reports_current_when_unified_cache_is_populated(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    _seed_unified_cache(repo, [mod_py])

    payload = check_freshness(repo)
    assert payload["session_count"] == 0
    assert payload["stale_count"] == 0
    assert payload["unknown_count"] == 0
    assert not payload.get("result_incomplete")
    assert payload["unified_cache"]["status"] == "current"

    runner = CliRunner()
    result = runner.invoke(app, ["freshness", str(repo), "--json"])
    assert result.exit_code == 0, result.output
    cli_payload = json.loads(result.stdout)
    assert cli_payload["unified_cache"]["status"] == "current"


def test_freshness_subdirectory_finds_root_unified_cache(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    (repo / ".git").mkdir()
    mod_py = src / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    _seed_unified_cache(repo, [mod_py])

    runner = CliRunner()
    result = runner.invoke(app, ["freshness", str(src), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert not payload.get("result_incomplete")
    assert payload["unified_cache"]["status"] == "current"


def test_freshness_reports_stale_when_code_changes_after_unified_cache(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    _seed_unified_cache(repo, [mod_py])

    mod_py.write_text("def alpha() -> int:\n    return 42\n", encoding="utf-8")
    st = mod_py.stat()
    os.utime(mod_py, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    payload = check_freshness(repo)
    assert payload["stale_count"] == 1
    assert payload["unified_cache"]["status"] == "stale"
    assert "manifest_v1.json" in render_freshness_text(payload)

    runner = CliRunner()
    result = runner.invoke(app, ["freshness", str(repo), "--json"])
    assert result.exit_code == 2, result.output


def test_freshness_fails_closed_on_tampered_unified_manifest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    _seed_unified_cache(repo, [mod_py])

    manifest_path = repo / MANIFEST_REL_PATH
    envelope = json.loads(manifest_path.read_text(encoding="utf-8"))
    envelope["mac"] = "0" * 64
    manifest_path.write_text(json.dumps(envelope), encoding="utf-8")

    payload = check_freshness(repo)
    assert payload["unknown_count"] == 1
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason"] == "cache_state_unreadable"
    assert payload["unified_cache"]["status"] == "unknown"

    runner = CliRunner()
    result = runner.invoke(app, ["freshness", str(repo), "--json"])
    assert result.exit_code == 2, result.output


def test_prepare_then_freshness_and_coverage_exit_zero_with_ready_views(tmp_path: Path) -> None:
    from tensor_grep.cli.unified_cache import load_unified_manifest
    from tensor_grep.core.reranker import hybrid_rerank
    from tensor_grep.core.retrieval_chunker import Chunk

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "billing.py"
    mod_py.write_text(
        "def compute_invoice_total(amount: int) -> int:\n    return amount + 1\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Billing\n", encoding="utf-8")

    runner = CliRunner()
    prep = runner.invoke(app, ["prepare", str(repo), "compute_invoice_total", "--json"])
    assert prep.exit_code == 0, prep.output

    # Also build hybrid_v1 and check that prepare + hybrid_v1 coexist cleanly.
    hybrid_rerank(
        "compute_invoice_total",
        [Chunk(file_path=str(mod_py), start_line=1, end_line=2, text=mod_py.read_text("utf-8"))],
        cache_root=repo,
    )

    manifest = load_unified_manifest(repo)
    assert manifest is not None
    for view_name in ("prepare_v1", "symbols_v1", "graph_v1", "hybrid_v1"):
        assert manifest["views"][view_name]["ready"] is True

    fresh_res = runner.invoke(app, ["freshness", str(repo), "--json"])
    assert fresh_res.exit_code == 0, fresh_res.output
    fresh_payload = json.loads(fresh_res.stdout)
    assert fresh_payload["status"] == "fresh"
    assert fresh_payload["stale_count"] == 0
    assert fresh_payload["unified_cache"]["status"] == "current"

    cov_res = runner.invoke(app, ["coverage", str(repo), "--json"])
    assert cov_res.exit_code == 0, cov_res.output
    cov_payload = json.loads(cov_res.stdout)
    assert cov_payload["unindexed"] == []
    assert cov_payload["complete"] is True


def test_hybrid_publication_skipped_with_telemetry_none_does_not_mark_hybrid_ready(
    tmp_path: Path, monkeypatch
) -> None:
    from tensor_grep.cli import prepare_service
    from tensor_grep.cli.unified_cache import load_unified_manifest
    from tensor_grep.core import reranker
    from tensor_grep.core.retrieval_chunker import Chunk

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    # Build generation 1 hybrid_v1 so index.sqlite3 already exists on disk.
    reranker.hybrid_rerank(
        "alpha",
        [Chunk(file_path=str(mod_py), start_line=1, end_line=2, text=mod_py.read_text("utf-8"))],
        cache_root=repo,
    )
    m1 = load_unified_manifest(repo)
    assert m1 is not None
    assert m1["views"]["hybrid_v1"]["ready"] is True

    # Advance to generation 2 and sync prepare/symbols/graph (leaving hybrid_v1 ready=False).
    mod_py.write_text("def alpha() -> int:\n    return 99\n", encoding="utf-8")
    st = mod_py.stat()
    os.utime(mod_py, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    prepare_service._build_prepare_payload(path=str(repo), query="alpha", claim=False)
    m2 = load_unified_manifest(repo)
    assert m2 is not None
    assert m2["merkle_root"] != m1["merkle_root"]
    assert m2["views"]["hybrid_v1"]["ready"] is False

    # Force hybrid_rerank to skip publish_confined due to size cap with telemetry=None.
    monkeypatch.setattr(reranker, "MAX_HYBRID_INDEX_BYTES", 10)
    order = reranker.hybrid_rerank(
        "alpha",
        [Chunk(file_path=str(mod_py), start_line=1, end_line=2, text=mod_py.read_text("utf-8"))],
        cache_root=repo,
        telemetry=None,
    )
    assert order == [0]
    after = load_unified_manifest(repo)
    assert after is not None
    assert after["merkle_root"] == m2["merkle_root"]
    assert after["views"]["hybrid_v1"]["ready"] is False


def test_incomplete_canonical_walk_deadline_or_unreadable_prevents_ready_true(
    tmp_path: Path, monkeypatch
) -> None:
    from tensor_grep.cli import prepare_service, repo_map
    from tensor_grep.cli.unified_cache import (
        collect_canonical_repo_files,
        compute_canonical_merkle_contract,
        load_unified_manifest,
        resolve_prepare_merkle_contract,
    )
    from tensor_grep.core.reranker import hybrid_rerank
    from tensor_grep.core.retrieval_chunker import Chunk

    orig_iter = repo_map._iter_repo_files
    for reason in ("deadline", "unreadable"):
        repo = tmp_path / f"repo_{reason}"
        repo.mkdir()
        (repo / ".git").mkdir()
        mod_py = repo / "mod.py"
        mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

        # Seed a healthy manifest first to verify freshness also goes UNKNOWN when incomplete.
        _seed_unified_cache(repo, [mod_py])
        manifest_path = repo / MANIFEST_REL_PATH
        manifest_path.unlink()

        def incomplete_iter(
            *args,
            _reason: str = reason,
            **kwargs,
        ):
            deadline_hit = kwargs.get("deadline_hit")
            unreadable_hit = kwargs.get("unreadable_hit")
            if _reason == "deadline" and deadline_hit is not None:
                deadline_hit.hit = True
            if _reason == "unreadable" and unreadable_hit is not None:
                unreadable_hit.record(PermissionError("denied"))
            return orig_iter(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(repo_map, "_iter_repo_files", incomplete_iter)

            _root, _code, _ctx, incomplete = collect_canonical_repo_files(repo)
            assert incomplete is True
            assert compute_canonical_merkle_contract(repo) is None
            assert resolve_prepare_merkle_contract(repo, [mod_py]) is None

            prepare_service._build_prepare_payload(path=str(repo), query="alpha", claim=False)
            assert load_unified_manifest(repo) is None

            hybrid_rerank(
                "alpha",
                [
                    Chunk(
                        file_path=str(mod_py),
                        start_line=1,
                        end_line=2,
                        text=mod_py.read_text("utf-8"),
                    )
                ],
                cache_root=repo,
            )
            assert load_unified_manifest(repo) is None

        # With an existing manifest on disk, incomplete walk reports UNKNOWN in freshness.
        _seed_unified_cache(repo, [mod_py])
        with monkeypatch.context() as mp:
            mp.setattr(repo_map, "_iter_repo_files", incomplete_iter)
            fresh_payload = check_freshness(repo)
            assert fresh_payload["unified_cache"]["status"] == "unknown"
            assert fresh_payload["result_incomplete"] is True


def test_post_walk_unreadable_source_fails_closed_across_merkle_and_freshness(
    tmp_path: Path, monkeypatch
) -> None:
    from tensor_grep.cli import coverage, prepare_service, unified_cache
    from tensor_grep.cli.unified_cache import (
        compute_canonical_merkle_contract,
        load_unified_manifest,
        resolve_prepare_merkle_contract,
    )
    from tensor_grep.core.reranker import hybrid_rerank
    from tensor_grep.core.retrieval_chunker import Chunk

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    other_py = repo / "other.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")
    other_py.write_text("def beta() -> int:\n    return 2\n", encoding="utf-8")

    orig_confined = unified_cache._confined_regular_op

    def fail_other_op(root: Path, path: Path, **kwargs):
        if Path(path).name == "other.py":
            raise PermissionError("simulated post-walk unreadable file")
        return orig_confined(root, path, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(unified_cache, "_confined_regular_op", fail_other_op)
        assert compute_canonical_merkle_contract(repo) is None
        assert resolve_prepare_merkle_contract(repo) is None

        prepare_service._build_prepare_payload(path=str(repo), query="alpha", claim=False)
        assert load_unified_manifest(repo) is None

        hybrid_rerank(
            "alpha",
            [
                Chunk(
                    file_path=str(mod_py),
                    start_line=1,
                    end_line=2,
                    text=mod_py.read_text("utf-8"),
                )
            ],
            cache_root=repo,
        )
        assert load_unified_manifest(repo) is None

    # With an existing valid manifest on disk, post-walk OSError causes freshness -> unknown
    # (result_incomplete=True) and coverage -> complete=False.
    _seed_unified_cache(repo, [mod_py, other_py])
    with monkeypatch.context() as mp:
        mp.setattr(unified_cache, "_confined_regular_op", fail_other_op)
        fresh_payload = check_freshness(repo)
        assert fresh_payload["unified_cache"]["status"] == "unknown"
        assert fresh_payload["result_incomplete"] is True
        cov_payload = coverage.check_coverage(repo)
        assert cov_payload["complete"] is False


def test_freshness_separates_stale_session_count_from_unified_cache_stale(
    tmp_path: Path, monkeypatch
) -> None:
    import tensor_grep.cli.session_store as session_store

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    _seed_unified_cache(repo, [mod_py])
    # Mutate mod.py so unified_cache becomes stale.
    mod_py.write_text("def alpha() -> int:\n    return 2\n", encoding="utf-8")
    st = mod_py.stat()
    os.utime(mod_py, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    class _Rec:
        def __init__(self, sid: str) -> None:
            self.session_id = sid

    monkeypatch.setattr(
        session_store,
        "list_sessions",
        lambda _p: [_Rec("session-current"), _Rec("session-stale")],
    )
    monkeypatch.setattr(
        session_store,
        "get_session",
        lambda sid, _p: {"id": sid},
    )

    def _check_session(payload: dict, **_kw) -> None:
        if payload["id"] == "session-stale":
            raise session_store.SessionStaleError("modified")

    monkeypatch.setattr(session_store, "_ensure_session_not_stale", _check_session)

    payload = check_freshness(repo)
    assert payload["session_count"] == 2
    assert payload["stale_session_count"] == 1
    assert payload["unified_cache_stale"] is True
    # Backward-compatible aggregate still counts both stale session and stale unified_cache.
    assert payload["stale_count"] == 2
    assert 'tg prepare <path> "<query>"' in payload["remediation"]
    assert 'tg search --index "<pattern>" <path>' in payload["remediation"]
    assert "tg session refresh <session_id> <path>" in payload["remediation"]
    assert "tg session open" not in payload["remediation"]


def test_freshness_v219_stale_unified_cache_after_fresh_session_open_and_prepare_recovery(
    tmp_path: Path,
) -> None:
    """Reproduce V219-03: prepare -> edit+revert (mtime bump) -> session open -> stale unified cache
    must disclose stale_views and actionable tg prepare remediation, then recover on re-prepare."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "billing.py"
    original_src = "def compute_invoice_total(amount: int) -> int:\n    return amount + 1\n"
    mod_py.write_text(original_src, encoding="utf-8")

    runner = CliRunner()
    prep = runner.invoke(app, ["prepare", str(repo), "compute_invoice_total", "--json"])
    assert prep.exit_code == 0, prep.output

    # Edit and revert content with a bumped mtime so unified_cache merkle mismatches.
    mod_py.write_text(
        "def compute_invoice_total(amount: int) -> int:\n    return amount + 99\n",
        encoding="utf-8",
    )
    mod_py.write_text(original_src, encoding="utf-8")
    st = mod_py.stat()
    os.utime(mod_py, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    opened = runner.invoke(app, ["session", "open", str(repo), "--json"])
    assert opened.exit_code == 0, opened.output

    payload = check_freshness(repo)
    assert payload["status"] == "stale"
    assert payload["session_count"] == 1
    assert payload["stale_session_count"] == 0
    assert payload["unified_cache_stale"] is True
    assert payload["stale_views"] == sorted(payload["stale_views"])
    assert len(payload["stale_views"]) > 0
    assert "prepare_v1" in payload["stale_views"]
    assert 'tg prepare <path> "<query>"' in payload["remediation"]
    assert 'tg search --index "<pattern>" <path>' in payload["remediation"]

    rendered = render_freshness_text(payload)
    assert f"stale_views: {', '.join(payload['stale_views'])}" in rendered
    assert f"remediation: {payload['remediation']}" in rendered

    cli_json = runner.invoke(app, ["freshness", str(repo), "--json"])
    assert cli_json.exit_code == 2, cli_json.output
    cli_payload = json.loads(cli_json.stdout)
    assert cli_payload["stale_views"] == payload["stale_views"]
    assert cli_payload["remediation"] == payload["remediation"]

    cli_text = runner.invoke(app, ["freshness", str(repo)])
    assert cli_text.exit_code == 2, cli_text.output
    assert "stale_views:" in cli_text.stdout
    assert "remediation:" in cli_text.stdout

    # Follow-through control: re-running prepare restores fresh state with empty stale_views
    # and no remediation key.
    re_prep = runner.invoke(app, ["prepare", str(repo), "compute_invoice_total", "--json"])
    assert re_prep.exit_code == 0, re_prep.output

    recovered = check_freshness(repo)
    assert recovered["status"] == "fresh"
    assert recovered["unified_cache_stale"] is False
    assert recovered["stale_views"] == []
    assert "remediation" not in recovered


def test_freshness_stale_views_falls_back_to_manifest_v1_without_view_map(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli.unified_cache import build_source_address_contract, save_unified_manifest

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    merkle_root, source_address = build_source_address_contract(repo, [mod_py])
    assert save_unified_manifest(repo, merkle_root, source_address=source_address, views={})

    mod_py.write_text("def alpha() -> int:\n    return 2\n", encoding="utf-8")
    st = mod_py.stat()
    os.utime(mod_py, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    payload = check_freshness(repo)
    assert payload["status"] == "stale"
    assert payload["unified_cache_stale"] is True
    assert payload["stale_views"] == ["manifest_v1"]
    assert 'tg prepare <path> "<query>"' in payload["remediation"]


def test_freshness_stale_views_falls_back_to_manifest_v1_when_all_views_unready(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli.unified_cache import build_source_address_contract

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    merkle_root, source_address = build_source_address_contract(repo, [mod_py])
    assert update_view_states(
        repo,
        merkle_root,
        {"prepare_v1": (False, 0), "symbols_v1": (False, 0)},
        source_address=source_address,
    )

    payload = check_freshness(repo)
    assert payload["status"] == "stale"
    assert payload["unified_cache_stale"] is True
    assert payload["stale_views"] == ["manifest_v1"]
    assert 'tg prepare <path> "<query>"' in payload["remediation"]


def test_freshness_tampered_manifest_discloses_manifest_v1_and_keeps_incomplete_remediation(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    _seed_unified_cache(repo, [mod_py])
    manifest_path = repo / MANIFEST_REL_PATH
    envelope = json.loads(manifest_path.read_text(encoding="utf-8"))
    envelope["mac"] = "0" * 64
    manifest_path.write_text(json.dumps(envelope), encoding="utf-8")

    payload = check_freshness(repo)
    assert payload["result_incomplete"] is True
    assert payload["stale_views"] == ["manifest_v1"]
    assert "UNRESOLVED" in payload["remediation"]


def test_prepare_edit_prepare_freshness_coverage_map_sequence(tmp_path: Path) -> None:
    import hashlib

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "tests").mkdir()
    invoice = repo / "invoice.py"
    invoice.write_text("def calculate_total(amount):\n    return amount * 2\n", encoding="utf-8")
    (repo / "client.py").write_text(
        "from invoice import calculate_total\nprint(calculate_total(1))\n", encoding="utf-8"
    )
    (repo / "tests" / "test_invoice.py").write_text(
        "from invoice import calculate_total\ndef test_ok():\n    assert calculate_total(2) == 4\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".tg_cache/\n.tensor-grep/\n", encoding="utf-8")

    runner = CliRunner()
    assert runner.invoke(app, ["prepare", str(repo), "calculate_total", "--json"]).exit_code == 0
    assert runner.invoke(app, ["freshness", str(repo), "--json"]).exit_code == 0
    assert runner.invoke(app, ["coverage", str(repo), "--json"]).exit_code == 0

    invoice.write_text(
        "# comment\ndef calculate_total(amount):\n    return amount * 2\n", encoding="utf-8"
    )
    assert runner.invoke(app, ["freshness", str(repo), "--json"]).exit_code == 2
    assert runner.invoke(app, ["coverage", str(repo), "--json"]).exit_code == 2

    # Repeat prepare must not report stale symbols_v1 as fresh when coverage is still stale.
    assert runner.invoke(app, ["prepare", str(repo), "calculate_total", "--json"]).exit_code == 0
    fresh_after_prepare = runner.invoke(app, ["freshness", str(repo), "--json"])
    cov_after_prepare = runner.invoke(app, ["coverage", str(repo), "--json"])
    assert fresh_after_prepare.exit_code == 2, fresh_after_prepare.output
    fresh_after_prepare_payload = json.loads(fresh_after_prepare.stdout)
    assert "symbols_v1" in fresh_after_prepare_payload["stale_views"]
    assert "tg map" in fresh_after_prepare_payload["remediation"]
    assert "tg prepare" in fresh_after_prepare_payload["remediation"]
    assert cov_after_prepare.exit_code == 2, cov_after_prepare.output

    # Incremental map must keep reused entries visible to coverage (no false "added").
    assert runner.invoke(app, ["map", str(repo), "--json"]).exit_code == 0
    cov_after_map = runner.invoke(app, ["coverage", str(repo), "--json"])
    assert cov_after_map.exit_code == 0, cov_after_map.output
    cov_payload = json.loads(cov_after_map.stdout)
    assert cov_payload["stale"] == []
    assert cov_payload["unindexed"] == []

    # Prepare after map aligns manifest_v1 so both freshness and coverage pass.
    assert runner.invoke(app, ["prepare", str(repo), "calculate_total", "--json"]).exit_code == 0
    assert runner.invoke(app, ["freshness", str(repo), "--json"]).exit_code == 0
    assert runner.invoke(app, ["coverage", str(repo), "--json"]).exit_code == 0

    # Unchanged warm map must preserve symbols_v1 SQLite bytes and keep both checks green.
    db_path = repo / ".tg_cache" / "symbols_v1" / "metadata.sqlite3"
    db_sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert runner.invoke(app, ["map", str(repo), "--json"]).exit_code == 0
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_sha_before
    assert runner.invoke(app, ["freshness", str(repo), "--json"]).exit_code == 0
    assert runner.invoke(app, ["coverage", str(repo), "--json"]).exit_code == 0


def test_prepare_add_file_prepare_marks_symbols_stale_until_map(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    invoice = repo / "invoice.py"
    invoice.write_text("def calculate_total(amount):\n    return amount * 2\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".tg_cache/\n.tensor-grep/\n", encoding="utf-8")

    runner = CliRunner()
    assert runner.invoke(app, ["prepare", str(repo), "calculate_total", "--json"]).exit_code == 0
    assert runner.invoke(app, ["freshness", str(repo), "--json"]).exit_code == 0
    assert runner.invoke(app, ["coverage", str(repo), "--json"]).exit_code == 0

    added = repo / "added.py"
    added.write_text("def new_helper():\n    return 7\n", encoding="utf-8")

    # Warm prepare after adding a new source file must not mark stale symbols_v1 fresh.
    assert runner.invoke(app, ["prepare", str(repo), "calculate_total", "--json"]).exit_code == 0
    fresh_after_prepare = runner.invoke(app, ["freshness", str(repo), "--json"])
    cov_after_prepare = runner.invoke(app, ["coverage", str(repo), "--json"])
    assert fresh_after_prepare.exit_code == 2, fresh_after_prepare.output
    assert "symbols_v1" in json.loads(fresh_after_prepare.stdout)["stale_views"]
    assert cov_after_prepare.exit_code == 2, cov_after_prepare.output

    # Refreshing map + prepare brings both freshness and coverage back to exit 0.
    assert runner.invoke(app, ["map", str(repo), "--json"]).exit_code == 0
    assert runner.invoke(app, ["prepare", str(repo), "calculate_total", "--json"]).exit_code == 0
    assert runner.invoke(app, ["freshness", str(repo), "--json"]).exit_code == 0
    assert runner.invoke(app, ["coverage", str(repo), "--json"]).exit_code == 0


def test_symbols_view_matches_snapshot_respects_expired_deadline_without_reading(
    tmp_path: Path, monkeypatch
) -> None:
    import time

    from tensor_grep.cli import unified_cache

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    runner = CliRunner()
    assert runner.invoke(app, ["map", str(repo), "--json"]).exit_code == 0

    called = False

    def fail_if_read(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("should not read files after deadline expires")

    monkeypatch.setattr(unified_cache, "_confined_regular_op", fail_if_read)
    assert (
        unified_cache.symbols_view_matches_snapshot(
            repo,
            allow_empty_seed=True,
            deadline_monotonic=time.monotonic() - 1.0,
        )
        is False
    )
    assert called is False
