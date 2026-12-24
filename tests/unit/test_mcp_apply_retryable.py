"""An apply that may have written must not be reported as retryable.

The native ``tg`` child is a stub: a script named ``run`` executed by this interpreter, so the
real argv builder, containment spawn and timeout run on every platform.
"""

import json
import sys
import types
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy, mcp_server, process_containment

# The stub rewrites the target before misbehaving, as a partly finished apply would.
_STUB = """\
import sys, time
from pathlib import Path
if "--apply" in sys.argv:
    Path(sys.argv[-1]).write_bytes(b"return 2\\n")
"""
_SLEEPS = "time.sleep(30)"
_HINT = "Files may already have been modified; check them and run tg_rewrite_plan again before applying."


@pytest.fixture
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    source = tmp_path / "sample.py"
    source.write_bytes(b"return 1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TG_MCP_ROOT", raising=False)
    monkeypatch.delenv("TG_FRONTDOOR_HOPS", raising=False)
    monkeypatch.setattr(
        mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: (Path(sys.executable), None)
    )
    return source


def _stub(target: Path, behaviour: str) -> None:
    (target.parent / "run").write_text(_STUB + behaviour + "\n", encoding="utf-8")


def _apply(target: Path, **kwargs: object) -> dict:
    payload, exit_code = mcp_server.execute_rewrite_apply_json(
        pattern="return 1",
        replacement="return 2",
        lang="python",
        path=str(target),
        trusted_local_cli=True,
        **kwargs,
    )
    assert exit_code == 1
    return json.loads(payload)["error"]


def test_timed_out_apply_is_not_retryable(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(target, _SLEEPS)
    monkeypatch.setenv("TG_MCP_REWRITE_TIMEOUT_SECONDS", "3")

    error = _apply(target)

    assert target.read_bytes() == b"return 2\n"  # it did write before the deadline
    assert error["code"] == "execution_failed"
    assert error["retryable"] is False
    assert _HINT in error["message"]


@pytest.mark.parametrize(
    "behaviour",
    [
        "sys.exit('permission denied')",  # io_error
        "sys.exit('panicked')",  # native_internal_error
        "pass",  # no output
        "print('not json')",
        "print('[]')",
        "sys.stdout.buffer.write(bytes([255]))",
        "sys.exit(2)",  # how a failed post-write verification or a native refusal looks
        "print('[' * 100000)",
        "print('{\\\"a\\\": ' + '[' * 100000 + ']' * 100000 + '}')",
        'print(\'{\\"error\\": {\\"message\\": \\"verify failed\\"}}\')',
    ],
)
def test_apply_without_a_usable_result_is_not_retryable(target: Path, behaviour: str) -> None:
    _stub(target, behaviour)

    error = _apply(target)

    assert error["retryable"] is False
    assert error["message"].endswith(_HINT)
    assert "Invalid rewrite input" not in error["message"]


def test_timed_out_plan_stays_retryable(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(target, _SLEEPS)
    monkeypatch.setenv("TG_MCP_REWRITE_TIMEOUT_SECONDS", "3")

    payload, _exit_code = mcp_server.execute_rewrite_plan_json(
        pattern="return 1", replacement="return 2", lang="python", path=str(target)
    )

    assert json.loads(payload)["error"]["retryable"] is True
    assert target.read_bytes() == b"return 1\n"


@pytest.mark.parametrize("cause", ["hop-limit", "missing-binary"])
def test_apply_that_never_started_stays_retryable(
    target: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    _stub(target, "pass")
    if cause == "hop-limit":
        monkeypatch.setenv("TG_FRONTDOOR_HOPS", "99")
    else:
        missing = target.parent / "no-such-tg.exe"
        monkeypatch.setattr(
            mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: (missing, None)
        )

    assert _apply(target)["retryable"] is True
    assert target.read_bytes() == b"return 1\n"


@pytest.mark.parametrize("failure", ["raises", "bad-json"])
def test_embedded_apply_failure_is_not_retryable(
    target: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    def apply(*_args: str) -> str:
        if failure == "raises":
            raise OSError("permission denied")
        return "not json"

    fake = types.ModuleType("tensor_grep.rust_core")
    fake.ast_rewrite_apply_json = apply  # type: ignore[attr-defined]
    fake.ast_rewrite_plan_json = apply  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tensor_grep.rust_core", fake)
    monkeypatch.setattr(mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: (None, "none"))
    monkeypatch.setattr(mcp_server, "_embedded_rewrite_available", lambda: True)

    error = _apply(target)

    assert error["retryable"] is False
    assert error["message"].endswith(_HINT)


def test_policy_failure_after_apply_is_not_retryable(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub(target, 'print(\'{"total_edits": 1, "edits": []}\')')
    (target.parent / "policy.json").write_text("{}", encoding="utf-8")

    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(
        apply_policy,
        "load_apply_policy",
        lambda *_a, **_k: types.SimpleNamespace(on_failure="warn", lint_cmd=None, test_cmd=None),
    )
    monkeypatch.setattr(apply_policy, "evaluate_apply_policy", explode)

    error = _apply(target, policy="policy.json")

    assert error["code"] == "policy_evaluation_failed"
    assert error["retryable"] is False
    assert error["message"].endswith(_HINT)


def test_os_error_after_launch_is_not_retryable(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub(target, "pass")

    def fail(_drain: object) -> None:
        raise OSError("drain could not start")

    monkeypatch.setattr(process_containment._BoundedCommandOutput, "start", fail)

    error = _apply(target)

    assert error["retryable"] is False
    assert error["message"].endswith(_HINT)


def test_unsupported_containment_is_not_retryable(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # raised by the real POSIX branch, reached on every platform through a patched seam
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise process_containment.ContainmentUnsupportedError("POSIX")

    monkeypatch.setattr(process_containment, "run_contained_command", refuse)

    error = _apply(target)

    assert error["retryable"] is False
    assert "containment is unavailable on this platform" in error["message"]
    assert "modified" not in error["message"]
    assert target.read_bytes() == b"return 1\n"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has a Job Object")
def test_posix_full_tree_refusal_is_the_unsupported_error(target: Path) -> None:
    with pytest.raises(process_containment.ContainmentUnsupportedError):
        process_containment.run_contained_command(["true"], timeout=1, require_full_tree=True)


@pytest.mark.parametrize("behaviour", ["pass", "print('[' * 100000)"])
def test_unusable_plan_output_carries_no_apply_advice(target: Path, behaviour: str) -> None:
    _stub(target, behaviour)

    payload, _exit_code = mcp_server.execute_rewrite_plan_json(
        pattern="return 1", replacement="return 2", lang="python", path=str(target)
    )
    error = json.loads(payload)["error"]

    assert error["code"] == "invalid_output"
    assert "retryable" not in error
    assert "modified" not in error["message"]


def test_internal_error_after_a_write_is_not_retryable(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write_then_raise(**_kwargs: object) -> None:
        target.write_bytes(b"return 2\n")
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp_server, "execute_rewrite_apply_json", write_then_raise)

    error = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="return 1", replacement="return 2", lang="python", path=str(target)
        )
    )["error"]

    assert error["code"] == "internal_error"
    assert error["retryable"] is False
    assert error["message"].endswith(_HINT)
