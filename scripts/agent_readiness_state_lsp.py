from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_SUBPROCESS_CASE_TIMEOUT_S = 30
_CHECKPOINT_GIT_CALL_COUNT = 8
_CHECKPOINT_TG_CALL_COUNT = 2
_LEDGER_FRESH_CALL_COUNT = 2
_LEDGER_CORRUPT_TRIAL_COUNT = 3
_LEDGER_CALLS_PER_TRIAL = 4
_LSP_RESPONSE_WAIT_COUNT = 4
_LSP_SHUTDOWN_WAIT_S = 10
_LSP_EOF_WAIT_S = 5
_LSP_TREE_KILL_WAIT_S = 5
_LSP_REAP_WAIT_S = 5
_LSP_THREAD_JOIN_WAIT_S = 2
_LSP_HEADROOM_S = (
    _LSP_SHUTDOWN_WAIT_S
    + _LSP_EOF_WAIT_S
    + _LSP_TREE_KILL_WAIT_S
    + _LSP_REAP_WAIT_S
    + 2 * _LSP_THREAD_JOIN_WAIT_S
)


class StateLspReadinessError(RuntimeError):
    """Raised when a state-integrity or LSP readiness check fails."""


class StateLspReadinessSkip(StateLspReadinessError):
    """Raised when a state-integrity or LSP check cannot run on the host."""


class _LspStdoutEofError(StateLspReadinessError):
    """Raised when the LSP server closes stdout before answering a request."""


def state_and_lsp_integrity_budget_s() -> float:
    case_calls = (
        _CHECKPOINT_GIT_CALL_COUNT
        + _CHECKPOINT_TG_CALL_COUNT
        + _LEDGER_FRESH_CALL_COUNT
        + _LEDGER_CORRUPT_TRIAL_COUNT * _LEDGER_CALLS_PER_TRIAL
        + _LSP_RESPONSE_WAIT_COUNT
    )
    return float(case_calls * _SUBPROCESS_CASE_TIMEOUT_S + _LSP_HEADROOM_S)


def _default_tg_command_prefix() -> list[str]:
    if shutil.which("uv") is not None:
        return ["uv", "run", "--no-sync", "tg"]
    return [sys.executable, "-m", "tensor_grep"]


def _json_from_stdout(stdout: str) -> Any:
    stripped = stdout.strip()
    if not stripped:
        raise StateLspReadinessError("expected JSON output, got empty stdout")
    starts = [idx for idx in (stripped.find("{"), stripped.find("[")) if idx >= 0]
    if not starts:
        raise StateLspReadinessError(
            f"expected JSON output, found no JSON object or array in {stripped!r}"
        )
    decoder = json.JSONDecoder()
    payload, _offset = decoder.raw_decode(stripped[min(starts) :])
    return payload


def _run_cli(
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_s: int | None = None,
) -> subprocess.CompletedProcess[str]:
    effective_timeout = _SUBPROCESS_CASE_TIMEOUT_S if timeout_s is None else timeout_s
    return subprocess.run(
        list(command),
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=effective_timeout,
        check=False,
    )


def _run_git(repo_dir: Path, args: Sequence[str], *, env: dict[str, str]) -> str:
    completed = _run_cli(["git", "-C", str(repo_dir), *args], cwd=repo_dir, env=env)
    if completed.returncode != 0:
        raise StateLspReadinessError(
            f"git {' '.join(args)} failed (exit {completed.returncode}): "
            f"{completed.stderr.strip() or completed.stdout.strip() or '<empty>'}"
        )
    return completed.stdout


def _verify_checkpoint_symlink_undo(
    *,
    repo_root: Path,
    tg_cmd: Sequence[str],
    env: dict[str, str],
) -> str | None:
    if shutil.which("git") is None:
        return "checkpoint symlink undo skipped: git executable is not available"

    with tempfile.TemporaryDirectory(prefix="tg_readiness_ckpt_") as temp_dir:
        git_repo = Path(temp_dir) / "repo"
        git_repo.mkdir(parents=True, exist_ok=True)
        real_file = git_repo / "real.txt"
        real_file.write_text("original\n", encoding="utf-8")
        alias_link = git_repo / "alias.txt"
        try:
            alias_link.symlink_to("real.txt")
        except (OSError, NotImplementedError) as exc:
            return f"checkpoint symlink undo skipped: symlink creation unavailable ({exc})"

        _run_git(git_repo, ["init"], env=env)
        _run_git(git_repo, ["config", "core.symlinks", "true"], env=env)
        _run_git(git_repo, ["config", "user.email", "readiness@example.com"], env=env)
        _run_git(git_repo, ["config", "user.name", "Readiness Check"], env=env)
        _run_git(git_repo, ["add", "real.txt", "alias.txt"], env=env)
        _run_git(git_repo, ["commit", "-m", "init"], env=env)

        stage_out = _run_git(git_repo, ["ls-files", "--stage", "alias.txt"], env=env)
        if not stage_out.startswith("120000 "):
            return (
                "checkpoint symlink undo skipped: git did not record symlink mode 120000 "
                f"(got {stage_out.strip()!r})"
            )

        created = _run_cli(
            [*tg_cmd, "checkpoint", "create", str(git_repo), "--json"],
            cwd=repo_root,
            env=env,
        )
        if created.returncode != 0:
            raise StateLspReadinessError(
                "checkpoint create failed: "
                f"exit={created.returncode}, stderr={created.stderr.strip() or '<empty>'}"
            )
        create_payload = _json_from_stdout(created.stdout)
        checkpoint_id = (
            create_payload.get("checkpoint_id") if isinstance(create_payload, dict) else None
        )
        if not isinstance(checkpoint_id, str) or not checkpoint_id:
            raise StateLspReadinessError(
                f"checkpoint create returned invalid payload: {create_payload!r}"
            )

        alias_link.unlink()
        real_file.write_text("edited\n", encoding="utf-8")

        undone = _run_cli(
            [*tg_cmd, "checkpoint", "undo", checkpoint_id, str(git_repo), "--json"],
            cwd=repo_root,
            env=env,
        )
        if undone.returncode != 0:
            raise StateLspReadinessError(
                "checkpoint undo failed: "
                f"exit={undone.returncode}, stdout={undone.stdout.strip() or '<empty>'}, "
                f"stderr={undone.stderr.strip() or '<empty>'}"
            )
        undo_payload = _json_from_stdout(undone.stdout)
        if (
            not isinstance(undo_payload, dict)
            or undo_payload.get("checkpoint_id") != checkpoint_id
            or "error" in undo_payload
        ):
            raise StateLspReadinessError(
                f"checkpoint undo returned unexpected payload: {undo_payload!r}"
            )
        if not alias_link.is_symlink():
            raise StateLspReadinessError(
                "checkpoint undo converted tracked symlink alias.txt into a non-symlink"
            )
        target = os.readlink(alias_link)
        if target != "real.txt":
            raise StateLspReadinessError(
                f"checkpoint undo restored wrong symlink target {target!r}, expected 'real.txt'"
            )
        if real_file.read_text(encoding="utf-8") != "original\n":
            raise StateLspReadinessError("checkpoint undo did not restore real.txt contents")
        if alias_link.read_text(encoding="utf-8") != "original\n":
            raise StateLspReadinessError(
                "checkpoint undo restored alias.txt with wrong target content"
            )
        dirty = _run_git(git_repo, ["status", "--short", "--untracked-files=no"], env=env).strip()
        if dirty:
            raise StateLspReadinessError(f"checkpoint undo left tracked git diff: {dirty!r}")

    return None


def _verify_invalid_ledger_index_fail_closed(
    *,
    repo_root: Path,
    tg_cmd: Sequence[str],
    env: dict[str, str],
) -> None:
    with tempfile.TemporaryDirectory(prefix="tg_readiness_ledger_") as temp_dir:
        base = Path(temp_dir)
        fresh_dir = base / "fresh"
        fresh_dir.mkdir(parents=True, exist_ok=True)

        fresh_list = _run_cli(
            [*tg_cmd, "ledger", "list", str(fresh_dir), "--json"],
            cwd=repo_root,
            env=env,
        )
        if fresh_list.returncode != 0:
            raise StateLspReadinessError(
                f"fresh ledger list failed (exit {fresh_list.returncode}): "
                f"{fresh_list.stderr.strip() or '<empty>'}"
            )
        fresh_list_payload = _json_from_stdout(fresh_list.stdout)
        if fresh_list_payload.get("count") != 0:
            raise StateLspReadinessError(
                f"expected empty count on fresh ledger list, got {fresh_list_payload!r}"
            )

        fresh_claim = _run_cli(
            [
                *tg_cmd,
                "ledger",
                "claim",
                str(fresh_dir),
                "--symbol",
                "alpha",
                "--agent-id",
                "testA",
                "--json",
            ],
            cwd=repo_root,
            env=env,
        )
        if fresh_claim.returncode != 0:
            raise StateLspReadinessError(
                f"fresh ledger claim failed (exit {fresh_claim.returncode}): "
                f"{fresh_claim.stderr.strip() or '<empty>'}"
            )

        for idx, corrupt_bytes in enumerate((b"", b"[null]", b"[123]")):
            trial_dir = base / f"trial_{idx}"
            trial_dir.mkdir(parents=True, exist_ok=True)

            initial_claim = _run_cli(
                [
                    *tg_cmd,
                    "ledger",
                    "claim",
                    str(trial_dir),
                    "--symbol",
                    "alpha",
                    "--agent-id",
                    "testA",
                    "--json",
                ],
                cwd=repo_root,
                env=env,
            )
            if initial_claim.returncode != 0:
                raise StateLspReadinessError(
                    f"initial ledger claim failed: exit={initial_claim.returncode}, "
                    f"stderr={initial_claim.stderr.strip() or '<empty>'}"
                )

            initial_list = _run_cli(
                [*tg_cmd, "ledger", "list", str(trial_dir), "--json"],
                cwd=repo_root,
                env=env,
            )
            if (
                initial_list.returncode != 0
                or _json_from_stdout(initial_list.stdout).get("count") != 1
            ):
                raise StateLspReadinessError(
                    f"initial ledger list expected count=1, got exit={initial_list.returncode}, "
                    f"stdout={initial_list.stdout!r}"
                )

            index_path = trial_dir / ".tensor-grep" / "ledger" / "claims" / "index.json"
            if not index_path.is_file():
                raise StateLspReadinessError(f"expected ledger claims index at {index_path}")
            index_path.write_bytes(corrupt_bytes)

            corrupt_list = _run_cli(
                [*tg_cmd, "ledger", "list", str(trial_dir), "--json"],
                cwd=repo_root,
                env=env,
            )
            if corrupt_list.returncode == 0:
                raise StateLspReadinessError(
                    f"ledger list failed to reject corrupt index {corrupt_bytes!r}"
                )
            if index_path.read_bytes() != corrupt_bytes:
                raise StateLspReadinessError(
                    f"ledger list mutated corrupt index bytes for {corrupt_bytes!r}"
                )

            corrupt_claim = _run_cli(
                [
                    *tg_cmd,
                    "ledger",
                    "claim",
                    str(trial_dir),
                    "--symbol",
                    "beta",
                    "--agent-id",
                    "testB",
                    "--json",
                ],
                cwd=repo_root,
                env=env,
            )
            if corrupt_claim.returncode == 0:
                raise StateLspReadinessError(
                    f"ledger claim failed to reject corrupt index {corrupt_bytes!r}"
                )
            if index_path.read_bytes() != corrupt_bytes:
                raise StateLspReadinessError(
                    f"ledger claim overwrote corrupt index bytes for {corrupt_bytes!r}"
                )


def _send_lsp_frame(stdin: Any, message: dict[str, Any]) -> None:
    raw = json.dumps(message).encode("utf-8")
    header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
    stdin.write(header + raw)
    stdin.flush()


def _lsp_reader_worker(
    stdout: Any, out_queue: queue.Queue[dict[str, Any] | BaseException | None]
) -> None:
    try:
        while True:
            headers: dict[str, str] = {}
            while True:
                line = stdout.readline()
                if not line:
                    out_queue.put(None)
                    return
                if line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("ascii", errors="replace")
                if ":" in decoded:
                    key, value = decoded.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            length_raw = headers.get("content-length")
            if not length_raw:
                continue
            body = stdout.read(int(length_raw))
            if not body:
                out_queue.put(None)
                return
            out_queue.put(json.loads(body.decode("utf-8")))
    except BaseException as exc:  # pragma: no cover - defensive pipe cleanup
        out_queue.put(exc)


def _await_lsp_response(
    out_queue: queue.Queue[dict[str, Any] | BaseException | None],
    *,
    request_id: int,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    effective_timeout = float(_SUBPROCESS_CASE_TIMEOUT_S) if timeout_s is None else timeout_s
    deadline = time.monotonic() + effective_timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StateLspReadinessError(f"timed out waiting for LSP response id={request_id}")
        try:
            item = out_queue.get(timeout=remaining)
        except queue.Empty as exc:
            raise StateLspReadinessError(
                f"timed out waiting for LSP response id={request_id}"
            ) from exc
        if item is None:
            raise _LspStdoutEofError(
                f"LSP server closed stdout before answering request id={request_id}"
            )
        if isinstance(item, BaseException):
            raise StateLspReadinessError(f"LSP reader failed: {item}") from item
        if item.get("id") == request_id:
            return item


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=_LSP_TREE_KILL_WAIT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            # Child was launched with start_new_session=True, so its pgid == proc.pid even after exit.
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=_LSP_REAP_WAIT_S)
    except subprocess.TimeoutExpired:
        pass


def _verify_lsp_references_include_declaration(
    *,
    repo_root: Path,
    tg_cmd: Sequence[str],
    env: dict[str, str],
) -> str | None:
    with tempfile.TemporaryDirectory(prefix="tg_readiness_lsp_") as temp_dir:
        workspace = Path(temp_dir).resolve()
        (workspace / "pyproject.toml").write_text(
            '[project]\nname = "tg-readiness-lsp-probe"\nversion = "0.0.1"\n',
            encoding="utf-8",
        )
        service_path = workspace / "service.py"
        consumer_path = workspace / "consumer.py"
        service_text = "def create_invoice(total: int) -> int:\n    return total + 1\n"
        consumer_text = "from service import create_invoice\n\nresult = create_invoice(3)\n"
        service_path.write_text(service_text, encoding="utf-8")
        consumer_path.write_text(consumer_text, encoding="utf-8")

        service_uri = service_path.as_uri()
        consumer_uri = consumer_path.as_uri()

        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [*tg_cmd, "lsp", "--provider", "native"],
            cwd=repo_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs,
        )
        stderr_chunks: list[bytes] = []

        def _drain_stderr() -> None:
            if proc.stderr is not None:
                stderr_chunks.append(proc.stderr.read())

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        msg_queue: queue.Queue[dict[str, Any] | BaseException | None] = queue.Queue()
        reader_thread = threading.Thread(
            target=_lsp_reader_worker,
            args=(proc.stdout, msg_queue),
            daemon=True,
        )
        reader_thread.start()

        try:
            assert proc.stdin is not None
            _send_lsp_frame(
                proc.stdin,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "processId": None,
                        "rootUri": workspace.as_uri(),
                        "capabilities": {},
                    },
                },
            )
            try:
                _await_lsp_response(msg_queue, request_id=1)
            except _LspStdoutEofError:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=_LSP_EOF_WAIT_S)
                    except subprocess.TimeoutExpired:
                        pass
                if proc.poll() is not None:
                    stderr_thread.join(timeout=float(_LSP_THREAD_JOIN_WAIT_S))
                    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
                    if "optional 'ast' extra" in stderr_text:
                        return "LSP references check skipped: optional 'ast' extra is not installed"
                raise

            _send_lsp_frame(proc.stdin, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
            _send_lsp_frame(
                proc.stdin,
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": service_uri,
                            "languageId": "python",
                            "version": 1,
                            "text": service_text,
                        }
                    },
                },
            )
            _send_lsp_frame(
                proc.stdin,
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": consumer_uri,
                            "languageId": "python",
                            "version": 1,
                            "text": consumer_text,
                        }
                    },
                },
            )

            _send_lsp_frame(
                proc.stdin,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "textDocument/references",
                    "params": {
                        "textDocument": {"uri": consumer_uri},
                        "position": {"line": 2, "character": 10},
                        "context": {"includeDeclaration": True},
                    },
                },
            )
            with_decl_resp = _await_lsp_response(msg_queue, request_id=2)
            with_decl_rows = with_decl_resp.get("result") or []

            def _norm_uri(uri: object) -> object:
                if isinstance(uri, str) and os.name == "nt":
                    return uri.lower()
                return uri

            with_decl_points = {
                (
                    _norm_uri(row.get("uri")),
                    ((row.get("range") or {}).get("start") or {}).get("line"),
                )
                for row in with_decl_rows
                if isinstance(row, dict)
            }
            if with_decl_points != {(_norm_uri(service_uri), 0), (_norm_uri(consumer_uri), 2)}:
                raise StateLspReadinessError(
                    "LSP references with includeDeclaration=true expected service line 0 and "
                    f"consumer line 2, got {with_decl_rows!r}"
                )

            _send_lsp_frame(
                proc.stdin,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "textDocument/references",
                    "params": {
                        "textDocument": {"uri": consumer_uri},
                        "position": {"line": 2, "character": 10},
                        "context": {"includeDeclaration": False},
                    },
                },
            )
            without_decl_resp = _await_lsp_response(msg_queue, request_id=3)
            without_decl_rows = without_decl_resp.get("result") or []
            without_decl_points = {
                (
                    _norm_uri(row.get("uri")),
                    ((row.get("range") or {}).get("start") or {}).get("line"),
                )
                for row in without_decl_rows
                if isinstance(row, dict)
            }
            if without_decl_points != {(_norm_uri(consumer_uri), 2)}:
                raise StateLspReadinessError(
                    "LSP references with includeDeclaration=false expected consumer line 2 only, "
                    f"got {without_decl_rows!r}"
                )

            _send_lsp_frame(
                proc.stdin,
                {"jsonrpc": "2.0", "id": 4, "method": "shutdown", "params": None},
            )
            _await_lsp_response(msg_queue, request_id=4)
            _send_lsp_frame(proc.stdin, {"jsonrpc": "2.0", "method": "exit", "params": None})
            proc.stdin.close()
            exit_code = proc.wait(timeout=_LSP_SHUTDOWN_WAIT_S)
            if exit_code != 0:
                stderr_thread.join(timeout=float(_LSP_THREAD_JOIN_WAIT_S))
                stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
                raise StateLspReadinessError(
                    f"LSP server exited with code {exit_code} on shutdown: {stderr_text or '<empty>'}"
                )
        finally:
            _terminate_process_tree(proc)
            reader_thread.join(timeout=float(_LSP_THREAD_JOIN_WAIT_S))
            stderr_thread.join(timeout=float(_LSP_THREAD_JOIN_WAIT_S))
            for stream, blocked in (
                (proc.stdin, False),
                (proc.stdout, reader_thread.is_alive()),
                (proc.stderr, stderr_thread.is_alive()),
            ):
                if stream is not None and not blocked:
                    try:
                        stream.close()
                    except OSError:
                        pass

    return None


def run_state_and_lsp_integrity_checks(
    repo_root: Path,
    *,
    env: dict[str, str],
    tg_cmd_prefix: Sequence[str] | None = None,
) -> None:
    tg_cmd = list(tg_cmd_prefix) if tg_cmd_prefix is not None else _default_tg_command_prefix()
    skip_reasons: list[str] = []

    _verify_invalid_ledger_index_fail_closed(repo_root=repo_root, tg_cmd=tg_cmd, env=env)
    lsp_skip = _verify_lsp_references_include_declaration(
        repo_root=repo_root, tg_cmd=tg_cmd, env=env
    )
    if lsp_skip:
        skip_reasons.append(lsp_skip)
    ckpt_skip = _verify_checkpoint_symlink_undo(repo_root=repo_root, tg_cmd=tg_cmd, env=env)
    if ckpt_skip:
        skip_reasons.append(ckpt_skip)

    if skip_reasons:
        raise StateLspReadinessSkip("; ".join(skip_reasons))


_PYTEST_SKIPPED_RE = re.compile(r"\b(\d+)\s+skipped\b")


def extract_nested_skipped_count(stdout: str) -> int:
    for line in reversed(stdout.splitlines()):
        match = _PYTEST_SKIPPED_RE.search(line)
        if match is not None and ("passed" in line or "failed" in line or " in " in line):
            return int(match.group(1))
    return 0


def build_readiness_summary(results: list[dict[str, Any]]) -> dict[str, int]:
    nested_skipped = sum(
        result["nested_skipped"]
        for result in results
        if isinstance(result, dict)
        and isinstance(result.get("nested_skipped"), int)
        and not isinstance(result.get("nested_skipped"), bool)
        and result["nested_skipped"] > 0
    )
    summary = {
        "passed": sum(
            1 for result in results if isinstance(result, dict) and result.get("status") == "passed"
        ),
        "failed": sum(
            1 for result in results if isinstance(result, dict) and result.get("status") == "failed"
        ),
        "skipped": sum(
            1
            for result in results
            if isinstance(result, dict) and result.get("status") == "skipped"
        ),
    }
    if nested_skipped > 0:
        summary["nested_skipped"] = nested_skipped
    return summary
