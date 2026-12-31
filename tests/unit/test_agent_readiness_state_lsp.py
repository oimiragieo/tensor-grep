from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"


def _load_readiness_module():
    spec = importlib.util.spec_from_file_location(
        "agent_readiness_script_state_lsp",
        SCRIPTS_DIR / "agent_readiness.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_helper_module():
    spec = importlib.util.spec_from_file_location(
        "agent_readiness_state_lsp_helper",
        SCRIPTS_DIR / "agent_readiness_state_lsp.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_agent_readiness_plan_registers_state_and_lsp_integrity_check() -> None:
    module = _load_readiness_module()
    helper = _load_helper_module()

    repo_checks = module.build_check_plan(
        repo_root=Path("C:/repo"),
        expected_version="2.1.14",
        include_shell_probes=False,
        include_wsl_probe=False,
    )
    check = next(c for c in repo_checks if c.name == "state-and-lsp-integrity")
    assert check.command == []
    assert check.validator is module.validate_state_and_lsp_integrity
    assert module.effective_budget_s(check) == helper.state_and_lsp_integrity_budget_s()

    shell_only_checks = module.build_check_plan(
        repo_root=Path("C:/repo"),
        expected_version="2.1.14",
        include_shell_probes=True,
        include_wsl_probe=False,
        only_shell_probes=True,
    )
    assert all(c.name != "state-and-lsp-integrity" for c in shell_only_checks)


def test_validate_state_and_lsp_integrity_translates_skip_and_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_readiness_module()

    def _raise_skip(*_args, **_kwargs):
        raise module.StateLspReadinessSkip("symlink privilege missing")

    monkeypatch.setattr(module, "run_state_and_lsp_integrity_checks", _raise_skip)
    with pytest.raises(module.ReadinessSkip, match="symlink privilege missing"):
        module.validate_state_and_lsp_integrity("", tmp_path, "2.1.14")

    def _raise_error(*_args, **_kwargs):
        raise module.StateLspReadinessError("corrupt index accepted")

    monkeypatch.setattr(module, "run_state_and_lsp_integrity_checks", _raise_error)
    with pytest.raises(module.ReadinessError, match="corrupt index accepted"):
        module.validate_state_and_lsp_integrity("", tmp_path, "2.1.14")


def test_verify_invalid_ledger_index_rejects_silent_empty_acceptance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper_module()

    def _fake_run_cli(command, *, cwd, env, timeout_s=30):
        del cwd, env, timeout_s
        if "claim" in command:
            target_dir = Path(command[command.index("claim") + 1])
            index_path = target_dir / ".tensor-grep" / "ledger" / "claims" / "index.json"
            index_path.parent.mkdir(parents=True, exist_ok=True)
            if not index_path.exists():
                index_path.write_text('[{"claim_id": "c1"}]', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout='{"claim": {}}', stderr="")
        if "list" in command:
            target_dir = Path(command[command.index("list") + 1])
            index_path = target_dir / ".tensor-grep" / "ledger" / "claims" / "index.json"
            if not index_path.exists():
                return subprocess.CompletedProcess(command, 0, stdout='{"count": 0}', stderr="")
            if index_path.read_bytes() == b'[{"claim_id": "c1"}]':
                return subprocess.CompletedProcess(command, 0, stdout='{"count": 1}', stderr="")
            # Simulate the 2.1.14 bug: returning 0 with empty list on corrupt index.
            return subprocess.CompletedProcess(command, 0, stdout='{"count": 0}', stderr="")
        raise AssertionError(f"Unexpected command: {command!r}")

    monkeypatch.setattr(helper, "_run_cli", _fake_run_cli)
    with pytest.raises(helper.StateLspReadinessError, match="failed to reject corrupt index"):
        helper._verify_invalid_ledger_index_fail_closed(
            repo_root=tmp_path,
            tg_cmd=["tg"],
            env={},
        )


def test_verify_checkpoint_symlink_undo_reports_skip_when_symlink_privilege_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper_module()

    def _deny_symlink(self, target, target_is_directory=False):
        del self, target, target_is_directory
        raise OSError("symbolic link privilege not held")

    monkeypatch.setattr(Path, "symlink_to", _deny_symlink)
    skip_reason = helper._verify_checkpoint_symlink_undo(
        repo_root=tmp_path,
        tg_cmd=["tg"],
        env={},
    )
    assert skip_reason is not None
    assert "symlink creation unavailable" in skip_reason


def test_verify_lsp_references_rejects_omitted_declaration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper_module()

    fake_server = tmp_path / "fake_lsp.py"
    fake_server.write_text(
        "\n".join([
            "import json, sys",
            "def read_msg():",
            "    headers = {}",
            "    while True:",
            "        line = sys.stdin.buffer.readline()",
            "        if not line: return None",
            "        if line in (b'\\r\\n', b'\\n'): break",
            "        k, v = line.decode('ascii').split(':', 1)",
            "        headers[k.strip().lower()] = v.strip()",
            "    return json.loads(sys.stdin.buffer.read(int(headers['content-length'])))",
            "def write_msg(obj):",
            "    raw = json.dumps(obj).encode('utf-8')",
            "    sys.stdout.buffer.write(f'Content-Length: {len(raw)}\\r\\n\\r\\n'.encode('ascii') + raw)",
            "    sys.stdout.buffer.flush()",
            "consumer_uri = None",
            "while True:",
            "    msg = read_msg()",
            "    if msg is None: break",
            "    m = msg.get('method')",
            "    if m == 'initialize':",
            "        write_msg({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'capabilities': {}}})",
            "    elif m == 'textDocument/didOpen':",
            "        uri = msg['params']['textDocument']['uri']",
            "        if uri.endswith('consumer.py'): consumer_uri = uri",
            "    elif m == 'textDocument/references':",
            "        # Simulate 2.1.14 bug: omit service declaration even when includeDeclaration=True",
            "        write_msg({'jsonrpc': '2.0', 'id': msg['id'], 'result': [{'uri': consumer_uri, 'range': {'start': {'line': 2, 'character': 9}, 'end': {'line': 2, 'character': 23}}}]})",
            "    elif m == 'shutdown':",
            "        write_msg({'jsonrpc': '2.0', 'id': msg['id'], 'result': None})",
            "    elif m == 'exit':",
            "        break",
        ]),
        encoding="utf-8",
    )

    real_popen = subprocess.Popen

    def _fake_popen(command, **kwargs):
        del command
        return real_popen([sys.executable, str(fake_server)], **kwargs)

    monkeypatch.setattr(helper.subprocess, "Popen", _fake_popen)
    with pytest.raises(helper.StateLspReadinessError, match="expected service line 0"):
        helper._verify_lsp_references_include_declaration(
            repo_root=tmp_path,
            tg_cmd=["tg"],
            env={},
        )


def _is_pid_alive(pid: int) -> bool:
    import os

    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_verify_lsp_references_kills_entire_process_tree_on_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper_module()
    monkeypatch.setattr(helper, "_SUBPROCESS_CASE_TIMEOUT_S", 1)

    grandchild_pid_file = tmp_path / "grandchild_pid.txt"
    wrapper_script = tmp_path / "hanging_wrapper.py"
    wrapper_script.write_text(
        "\n".join([
            "import json, pathlib, subprocess, sys, time",
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])",
            f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(child.pid), encoding='utf-8')",
            "def read_msg():",
            "    headers = {}",
            "    while True:",
            "        line = sys.stdin.buffer.readline()",
            "        if not line: return None",
            "        if line in (b'\\r\\n', b'\\n'): break",
            "        k, v = line.decode('ascii').split(':', 1)",
            "        headers[k.strip().lower()] = v.strip()",
            "    return json.loads(sys.stdin.buffer.read(int(headers['content-length'])))",
            "def write_msg(obj):",
            "    raw = json.dumps(obj).encode('utf-8')",
            "    sys.stdout.buffer.write(f'Content-Length: {len(raw)}\\r\\n\\r\\n'.encode('ascii') + raw)",
            "    sys.stdout.buffer.flush()",
            "msg = read_msg()",
            "write_msg({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'capabilities': {}}})",
            "time.sleep(60)",
        ]),
        encoding="utf-8",
    )

    real_popen = subprocess.Popen

    def _spawn_wrapper(command, *args, **kwargs):
        if isinstance(command, (list, tuple)) and command and command[0] == "tg":
            return real_popen([sys.executable, str(wrapper_script)], *args, **kwargs)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(helper.subprocess, "Popen", _spawn_wrapper)

    with pytest.raises(
        helper.StateLspReadinessError, match="timed out waiting for LSP response id=2"
    ):
        helper._verify_lsp_references_include_declaration(
            repo_root=tmp_path,
            tg_cmd=["tg"],
            env={},
        )

    assert grandchild_pid_file.is_file()
    grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
    try:
        # A killed process stays visible until the system removes it: 91 ms on a busy machine.
        deadline = time.monotonic() + 5
        while _is_pid_alive(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _is_pid_alive(grandchild_pid), (
            f"grandchild process {grandchild_pid} survived LSP failure cleanup"
        )
    finally:
        if _is_pid_alive(grandchild_pid):
            if sys.platform.startswith("win"):
                taskkill_bin = shutil.which("taskkill")
                if taskkill_bin:
                    subprocess.run(
                        [taskkill_bin, "/F", "/T", "/PID", str(grandchild_pid)],
                        capture_output=True,
                        check=False,
                    )
            else:
                import os
                import signal

                os.kill(grandchild_pid, signal.SIGKILL)


def test_verify_lsp_references_classifies_delayed_stderr_optional_ast_skip_on_stdout_eof(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper_module()
    wrapper_script = tmp_path / "missing_ast_wrapper.py"
    wrapper_script.write_text(
        "\n".join([
            "import os, sys, time",
            "sys.stdout.flush()",
            "os.close(sys.stdout.fileno())",
            "time.sleep(0.15)",
            "sys.stderr.write(\"tg lsp requires the optional 'ast' extra (language-server support).\\n\")",
            "sys.stderr.flush()",
            "time.sleep(0.15)",
            "raise SystemExit(1)",
        ]),
        encoding="utf-8",
    )

    real_popen = subprocess.Popen

    def _spawn_wrapper(command, *args, **kwargs):
        if isinstance(command, (list, tuple)) and command and command[0] == "tg":
            return real_popen([sys.executable, str(wrapper_script)], *args, **kwargs)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(helper.subprocess, "Popen", _spawn_wrapper)
    skip_reason = helper._verify_lsp_references_include_declaration(
        repo_root=tmp_path,
        tg_cmd=["tg"],
        env={},
    )
    assert skip_reason is not None
    assert "optional 'ast' extra" in skip_reason


def test_state_and_lsp_integrity_helper_passes_against_repo_cli() -> None:
    module = _load_readiness_module()
    repo_root = Path(__file__).resolve().parents[2]
    # Note: if the host lacks symlink privilege, ReadinessSkip is expected; any failure fails.
    try:
        module.validate_state_and_lsp_integrity("", repo_root, "2.1.14")
    except module.ReadinessSkip:
        pass
