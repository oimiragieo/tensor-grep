"""Bound stale implicit payload recovery through the existing authenticated handler."""

import errno
import io
import json
from types import SimpleNamespace

import pytest

from tensor_grep.cli import session_daemon as sd
from tests.unit.test_session_daemon_active_payload_lifetime import _handle
from tests.unit.test_session_daemon_active_payload_lifetime import owned_daemon as owned_daemon


def _observe_opens(owned, monkeypatch):
    calls = []

    def opener(path, **kwargs):
        result = owned.opener(path, **kwargs)
        calls.append((result.session_id, kwargs.get("deadline_monotonic")))
        return result

    monkeypatch.setattr(sd, "open_session", opener)
    return calls


def test_missing_owned_implicit_payload_reopens_once_with_original_deadline(
    owned_daemon, monkeypatch
):
    owned = owned_daemon
    calls = _observe_opens(owned, monkeypatch)
    loads = []

    def lose_first_payload(cache, session_id, path, **kwargs):
        loads.append(session_id)
        if len(loads) == 1:
            owned.payloads[session_id].unlink()
        return owned.load(cache, session_id, path, **kwargs)

    monkeypatch.setattr(sd, "_load_payload_with_status_retry", lose_first_payload)
    response = _handle(owned, 20)
    assert response.get("ok") is True, response
    assert len(calls) == 2, "missing implicit payload was not reacquired exactly once"
    assert calls[0][0] != calls[1][0]
    assert calls[0][1] == calls[1][1], "reacquisition reset the original work deadline"
    assert loads == [calls[0][0], calls[1][0]]
    assert owned.payloads[calls[1][0]].exists()


def test_repeated_owned_payload_loss_returns_existing_error_with_at_most_one_reopen(
    owned_daemon, monkeypatch
):
    owned = owned_daemon
    calls = _observe_opens(owned, monkeypatch)

    def lose_every_payload(cache, session_id, path, **kwargs):
        owned.payloads[session_id].unlink()
        return owned.load(cache, session_id, path, **kwargs)

    monkeypatch.setattr(sd, "_load_payload_with_status_retry", lose_every_payload)
    response = _handle(owned, 20)
    assert response["error"]["code"] == "invalid_request"
    assert len(calls) <= 2, "repeated payload loss caused unbounded reacquisition"
    assert all(deadline == calls[0][1] for _, deadline in calls)


@pytest.mark.parametrize("failure", ["root-mismatch", "permission", "unrelated-missing"])
def test_non_retryable_load_failure_does_not_reopen_implicit_session(
    owned_daemon, monkeypatch, failure
):
    owned = owned_daemon
    calls = _observe_opens(owned, monkeypatch)

    def refuse_load(cache, session_id, path, **kwargs):
        payload_path = owned.payloads[session_id]
        if failure == "root-mismatch":
            raise ValueError(f"Session root mismatch for {session_id}: controlled fixture")
        if failure == "permission":
            raise PermissionError(errno.EACCES, "controlled permission failure", str(payload_path))
        raise FileNotFoundError(
            errno.ENOENT, "unrelated missing fixture", str(owned.root / "unrelated.json")
        )

    monkeypatch.setattr(sd, "_load_payload_with_status_retry", refuse_load)
    response = _handle(owned, 20)
    assert response["error"]["code"] == "invalid_request"
    assert len(calls) == 1, "non-payload-loss failure was retried as a stale implicit ID"


def test_explicit_health_missing_payload_does_not_create_implicit_session(
    owned_daemon, monkeypatch
):
    owned = owned_daemon
    opened = owned.opener(str(owned.root))
    owned.payloads[opened.session_id].unlink()
    calls = _observe_opens(owned, monkeypatch)
    handler = sd._SessionDaemonHandler.__new__(sd._SessionDaemonHandler)
    handler.server = owned.server
    handler.connection = SimpleNamespace(settimeout=lambda value: None, close=lambda: None)
    handler.rfile = io.BytesIO(
        (
            json.dumps({
                "command": "health",
                "session_id": opened.session_id,
                "path": str(owned.root),
                "token": "owned-token",
            })
            + "\n"
        ).encode()
    )
    handler.wfile = io.BytesIO()
    sd._SessionDaemonHandler.handle(handler)
    response = json.loads(handler.wfile.getvalue())
    assert response["error"]["code"] == "invalid_request"
    assert not calls, "explicit health request unexpectedly created an implicit session"


def test_c2_f16_warm_daemon_health_rejects_externally_pruned_cached_session(
    owned_daemon, monkeypatch
):
    from tensor_grep.cli import session_daemon_deadlines, session_store

    monkeypatch.setattr(
        sd,
        "_load_payload_with_status_retry",
        session_daemon_deadlines._load_payload_with_status_retry,
    )
    opened = session_store.open_session(str(owned_daemon.root))
    session_id = opened.session_id

    def send_health() -> dict[str, object]:
        handler = sd._SessionDaemonHandler.__new__(sd._SessionDaemonHandler)
        handler.server = owned_daemon.server
        handler.connection = SimpleNamespace(settimeout=lambda value: None, close=lambda: None)
        handler.rfile = io.BytesIO(
            (
                json.dumps({
                    "command": "health",
                    "session_id": session_id,
                    "path": str(owned_daemon.root),
                    "token": "owned-token",
                })
                + "\n"
            ).encode()
        )
        handler.wfile = io.BytesIO()
        sd._SessionDaemonHandler.handle(handler)
        return json.loads(handler.wfile.getvalue())

    first = send_health()
    assert first["ok"] is True
    assert first["serve_cache"]["status"] == "miss"

    second = send_health()
    assert second["ok"] is True
    assert second["serve_cache"]["status"] == "hit"

    session_store._session_payload_path(owned_daemon.root.resolve(), session_id).unlink()

    third = send_health()
    assert third["error"]["code"] == "invalid_request"
    assert owned_daemon.server.payload_cache.get(session_id, str(owned_daemon.root)) is None
