"""An MCP rewrite on a folder that holds a UTF-16 file: the preview is partial, the apply refused."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

import tensor_grep
from tensor_grep.cli import ast_workflows, mcp_server
from tensor_grep.cli.runtime_paths import resolve_native_tg_binary

_REWRITE = {"pattern": "foo($A)", "replacement": "bar($A)", "lang": "python", "path": "."}
_REFUSAL = (
    "refusing to apply, nothing was changed: 1 UTF-16 source file(s) cannot be rewritten: wide.py"
)
needs_native = pytest.mark.skipif(resolve_native_tg_binary() is None, reason="no native tg")


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.py").write_text("foo(1)\n", encoding="utf-8")
    (tmp_path / "wide.py").write_text("foo(2)\n", encoding="utf-16")
    monkeypatch.chdir(tmp_path)


def _assert_incomplete(payload: dict[str, object]) -> None:
    assert "error" not in payload, payload
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "unreadable_path"
    assert "wide.py" in str(payload["incomplete_reason"])
    assert payload["incomplete"]["status"] is True  # type: ignore[index]


def _assert_refused(payload: dict[str, object], tmp_path: Path) -> None:
    message = payload["error"]["message"]  # type: ignore[index]
    assert "nothing was changed" in message and "wide.py" in message, message
    assert "may already have been modified" not in message
    assert "rollback" not in payload
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "foo(1)\n"


@needs_native
def test_a_folder_plan_keeps_the_readable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, monkeypatch)

    # What `tg run --rewrite` runs through the Python CLI; MCP tools take a single file.
    plan, exit_code = mcp_server.execute_rewrite_plan_json(**_REWRITE)

    payload = json.loads(plan)
    assert exit_code == 2
    _assert_incomplete(payload)
    assert [Path(edit["file"]).name for edit in payload["edits"]] == ["a.py"]
    assert [Path(name).name for name in payload["unparsed_files"]] == ["wide.py"]


@needs_native
@pytest.mark.parametrize("tool", ["tg_rewrite_plan", "tg_rewrite_diff"])
def test_an_mcp_preview_of_a_utf16_file_says_why_it_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    _project(tmp_path, monkeypatch)

    payload = json.loads(getattr(mcp_server, tool)(**_REWRITE | {"path": "wide.py"}))

    _assert_incomplete(payload)


@needs_native
@pytest.mark.parametrize("checkpoint", [False, True])
def test_a_folder_apply_is_refused_before_any_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checkpoint: bool
) -> None:
    _project(tmp_path, monkeypatch)

    payload, exit_code = mcp_server.execute_rewrite_apply_json(**_REWRITE, checkpoint=checkpoint)

    assert exit_code != 0
    _assert_refused(json.loads(payload), tmp_path)


@needs_native
def test_an_mcp_apply_to_a_utf16_file_is_refused_with_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, monkeypatch)
    before = (tmp_path / "wide.py").read_bytes()

    payload = json.loads(mcp_server.tg_rewrite_apply(**_REWRITE | {"path": "wide.py"}))

    _assert_refused(payload, tmp_path)
    assert (tmp_path / "wide.py").read_bytes() == before


def test_a_partial_plan_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {"total_edits": 0, "edits": [], "result_incomplete": True}
    plan |= {"incomplete_reason_class": "unreadable_path", "unparsed_files": ["wide.py"]}
    completed = subprocess.CompletedProcess([], 2, stdout=json.dumps(plan), stderr="tg: ...")
    monkeypatch.setattr(mcp_server, "_run_rewrite_subprocess", lambda *_a, **_k: completed)

    _assert_incomplete(json.loads(mcp_server._execute_rewrite_json_command(["tg"])))

    # Exit 2 without a plan that says it is partial stays an error.
    completed.stdout = json.dumps({"total_edits": 0, "edits": []})
    assert "error" in json.loads(mcp_server._execute_rewrite_json_command(["tg"]))


def test_the_embedded_engine_refusal_keeps_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: str) -> str:
        raise RuntimeError(f"AST rewrite failed: {_REFUSAL}")

    engine = types.SimpleNamespace(ast_rewrite_apply_json=refuse, ast_rewrite_plan_json=refuse)
    monkeypatch.setitem(sys.modules, "tensor_grep.rust_core", engine)
    monkeypatch.setattr(tensor_grep, "rust_core", engine, raising=False)

    payload = json.loads(
        mcp_server._execute_embedded_rewrite_json(
            pattern="foo($A)", replacement="bar($A)", lang="python", path=".", mode="apply"
        )
    )

    message = payload["error"]["message"]
    assert "wide.py" in message and "may already have been modified" not in message, message


def test_a_name_cannot_add_a_line_to_the_reason() -> None:
    breaks = ["\n", "\r", "\v", "\f", "\x1c", "\x85", "\u2028", "\u2029"]
    names = [f"a{mark}forged.py" for mark in breaks]
    plan = {"total_edits": 0, "edits": [], "unparsed_files": names}

    payload = json.loads(mcp_server._normalize_rewrite_json_payload(plan))

    assert len(payload["incomplete_reason"].splitlines()) == 1, payload["incomplete_reason"]
    assert payload["unparsed_files"] == names  # the field keeps the real names


def test_the_reason_reaches_the_terminal_without_controls(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = {"total_edits": 0, "edits": [], "incomplete_reason": "a\x1b]0;title\x07\x1b[2Jb.py"}
    monkeypatch.setattr(
        ast_workflows, "execute_rewrite_plan_json", lambda **_kwargs: (json.dumps(plan), 2)
    )

    assert ast_workflows.run_command("foo($A)", ".", rewrite="bar($A)", lang="python") == 2

    assert capsys.readouterr().err == "ab.py\n"


def test_warning_text_in_the_middle_of_an_error_is_not_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.py").write_text("foo(1)\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    warning = "tg: 1 UTF-16 source file(s) are not part of this rewrite: y.py"
    completed = subprocess.CompletedProcess([], 2, stdout="", stderr=f"Error: x\n{warning}\n")
    monkeypatch.setattr(mcp_server, "_run_rewrite_subprocess", lambda *_a, **_k: completed)
    monkeypatch.setattr(mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: ("tg", None))
    request = _REWRITE | {"path": "a.py"}

    assert "error" in json.loads(mcp_server.tg_rewrite_diff(**request))

    # After the counts that a preview prints first, it is the warning.
    completed.stderr = f"[rewrite] 1 overlapping edit(s) rejected\n{warning}\n"
    assert json.loads(mcp_server.tg_rewrite_diff(**request))["result_incomplete"] is True
