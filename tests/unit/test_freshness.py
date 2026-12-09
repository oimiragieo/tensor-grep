"""`tg freshness` -- has tg's persisted state drifted from the code?

The load-bearing test here is the one asserting that NO persisted state reports UNRESOLVED
rather than "current". A freshness command that gives a repo it has never indexed a clean
bill of health converts absence of evidence into evidence of currency, which is a worse
failure than not having the command.
"""

from __future__ import annotations

from pathlib import Path

from tensor_grep.cli.freshness import check_freshness, render_freshness_text


def test_no_persisted_state_is_unresolved_not_current(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")

    payload = check_freshness(tmp_path)

    assert payload["session_count"] == 0
    assert payload["stale_count"] == 0
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason"] == "no_persisted_state"
    assert "not a clean bill of health" in payload["remediation"]

    rendered = render_freshness_text(payload)
    assert "INCOMPLETE RESULT" in rendered


def test_zero_stale_alone_never_reads_as_healthy(tmp_path: Path) -> None:
    """MUTATION CONTROL for the test above, stated as the property a caller relies on:
    `stale_count == 0` is NOT sufficient to conclude "current" -- `result_incomplete` has to
    be consulted too. If the floor were removed, this asserts the exact reading that would
    then become wrong.
    """
    payload = check_freshness(tmp_path)

    healthy = payload["stale_count"] == 0 and not payload.get("result_incomplete")
    assert not healthy, (
        "an unindexed repo must never satisfy the healthy predicate; if it does, "
        "stale_count==0 has become a false all-clear"
    )


def test_an_unreadable_session_index_is_unresolved(tmp_path: Path, monkeypatch) -> None:
    """A check that cannot RUN has not passed. If the session index blows up, freshness is
    UNRESOLVED -- never silently reported as zero stale sessions.
    """
    import tensor_grep.cli.session_store as session_store

    def _boom(_path: str):
        raise OSError("index unreadable")

    monkeypatch.setattr(session_store, "list_sessions", _boom)

    payload = check_freshness(tmp_path)

    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason"] == "session_index_unreadable"
    assert "UNRESOLVED" in payload["remediation"]


def test_a_session_that_cannot_be_read_is_unknown_not_current(tmp_path: Path, monkeypatch) -> None:
    """An individual session tg cannot load must be UNKNOWN. Counting it as `current` would
    let one broken session silently certify the whole tree as fresh.
    """
    import tensor_grep.cli.session_store as session_store

    class _Record:
        session_id = "session-broken"

    monkeypatch.setattr(session_store, "list_sessions", lambda _path: [_Record()])

    def _boom(_session_id: str, _path: str):
        raise OSError("payload gone")

    monkeypatch.setattr(session_store, "get_session", _boom)

    payload = check_freshness(tmp_path)

    assert payload["session_count"] == 1
    assert payload["unknown_count"] == 1
    assert payload["stale_count"] == 0
    assert payload["sessions"][0]["status"] == "unknown"
    # Crucially: an unknown session does NOT let the tree report clean.
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason"] == "session_state_unreadable"


def test_a_current_session_reports_current(tmp_path: Path, monkeypatch) -> None:
    """The positive arm. Without it, every test above would pass against an implementation
    that simply never returns "current" for anything.
    """
    import tensor_grep.cli.session_store as session_store

    class _Record:
        session_id = "session-ok"

    monkeypatch.setattr(session_store, "list_sessions", lambda _path: [_Record()])
    monkeypatch.setattr(session_store, "get_session", lambda _s, _p: {"snapshot": []})
    monkeypatch.setattr(
        session_store, "_ensure_session_not_stale", lambda _payload, **_kwargs: None
    )

    payload = check_freshness(tmp_path)

    assert payload["session_count"] == 1
    assert payload["stale_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["sessions"][0]["status"] == "current"
    assert not payload.get("result_incomplete"), (
        "a repo with one genuinely current session IS a clean bill of health"
    )


def test_a_stale_session_is_counted_and_explained(tmp_path: Path, monkeypatch) -> None:
    import tensor_grep.cli.session_store as session_store

    class _Record:
        session_id = "session-stale"

    def _stale(_payload, **_kwargs):
        raise session_store.SessionStaleError("cached session files changed on disk")

    monkeypatch.setattr(session_store, "list_sessions", lambda _path: [_Record()])
    monkeypatch.setattr(session_store, "get_session", lambda _s, _p: {"snapshot": []})
    monkeypatch.setattr(session_store, "_ensure_session_not_stale", _stale)

    payload = check_freshness(tmp_path)

    assert payload["stale_count"] == 1
    assert payload["sessions"][0]["status"] == "stale"
    # The reason is carried through, not flattened to a bare boolean -- an agent that is told
    # "stale" without being told what moved cannot decide whether it matters.
    assert "changed on disk" in payload["sessions"][0]["detail"]
    assert "changed on disk" in render_freshness_text(payload)


def test_an_unexpected_staleness_error_is_unknown_never_current(
    tmp_path: Path, monkeypatch
) -> None:
    """The third broad handler, proven rather than pinned as `defensive`.

    `_ensure_session_not_stale` raising something OTHER than SessionStaleError means the
    freshness check did not run. A check that cannot run has not passed, so the only honest
    answer is UNKNOWN -- reporting "current" here would be a confident all-clear produced by
    a crash. Covering it is what lets the broad-handler ratchet classify it as disclosing
    instead of taking my word for it.
    """
    import tensor_grep.cli.session_store as session_store

    class _Record:
        session_id = "session-boom"

    def _unexpected(_payload, **_kwargs):
        raise RuntimeError("staleness probe exploded")

    monkeypatch.setattr(session_store, "list_sessions", lambda _path: [_Record()])
    monkeypatch.setattr(session_store, "get_session", lambda _s, _p: {"snapshot": []})
    monkeypatch.setattr(session_store, "_ensure_session_not_stale", _unexpected)

    payload = check_freshness(tmp_path)

    assert payload["sessions"][0]["status"] == "unknown"
    assert payload["stale_count"] == 0
    assert payload["unknown_count"] == 1
    # The exception CLASS is disclosed, not swallowed -- that is what makes this handler
    # classifiable as adding disclosure rather than suppressing a finding.
    assert "RuntimeError" in payload["sessions"][0]["detail"]
    assert payload["result_incomplete"] is True


def test_stale_session_only_discloses_session_refresh_remediation(
    tmp_path: Path, monkeypatch
) -> None:
    import tensor_grep.cli.session_store as session_store

    class _Record:
        session_id = "session-stale"

    monkeypatch.setattr(session_store, "list_sessions", lambda _path: [_Record()])
    monkeypatch.setattr(session_store, "get_session", lambda _s, _p: {"snapshot": []})

    def _stale(_payload, **_kwargs):
        raise session_store.SessionStaleError("cached session files changed on disk")

    monkeypatch.setattr(session_store, "_ensure_session_not_stale", _stale)

    payload = check_freshness(tmp_path)

    assert payload["status"] == "stale"
    assert payload["stale_session_count"] == 1
    assert payload["unified_cache_stale"] is False
    assert payload["stale_views"] == []
    assert "tg session refresh <session_id> <path>" in payload["remediation"]
    assert "tg session open" not in payload["remediation"]
    assert "tg prepare" not in payload["remediation"]

    rendered = render_freshness_text(payload)
    assert f"remediation: {payload['remediation']}" in rendered
    assert "stale_views:" not in rendered


def test_stale_session_recovers_after_refresh_session(tmp_path: Path) -> None:
    import os

    from tensor_grep.cli.session_store import open_session, refresh_session

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    mod_py = repo / "mod.py"
    mod_py.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")

    opened = open_session(str(repo))
    mod_py.write_text("def alpha() -> int:\n    return 2\n", encoding="utf-8")
    st = mod_py.stat()
    os.utime(mod_py, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    stale_payload = check_freshness(repo)
    assert stale_payload["status"] == "stale"
    assert stale_payload["stale_session_count"] == 1
    assert "tg session refresh <session_id> <path>" in stale_payload["remediation"]
    assert "tg session open" not in stale_payload["remediation"]

    refresh_session(opened.session_id, str(repo))

    recovered = check_freshness(repo)
    assert stale_payload["stale_session_count"] == 1
    assert recovered["stale_session_count"] == 0
    assert recovered["stale_count"] == 0
    assert recovered["status"] == "fresh"
    assert "remediation" not in recovered


def test_stale_plus_unknown_session_preserves_incomplete_remediation(
    tmp_path: Path, monkeypatch
) -> None:
    import tensor_grep.cli.session_store as session_store

    class _Rec:
        def __init__(self, sid: str) -> None:
            self.session_id = sid

    monkeypatch.setattr(
        session_store,
        "list_sessions",
        lambda _path: [_Rec("session-stale"), _Rec("session-boom")],
    )
    monkeypatch.setattr(session_store, "get_session", lambda sid, _p: {"id": sid})

    def _check(payload, **_kwargs):
        if payload["id"] == "session-stale":
            raise session_store.SessionStaleError("modified")
        raise RuntimeError("boom")

    monkeypatch.setattr(session_store, "_ensure_session_not_stale", _check)

    payload = check_freshness(tmp_path)

    assert payload["status"] == "stale"
    assert payload["result_incomplete"] is True
    assert "UNRESOLVED" in payload["remediation"]
    assert "tg session refresh" not in payload["remediation"]
