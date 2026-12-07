from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import typer

from tensor_grep.cli import _index_lock as _index_lock
from tensor_grep.cli import doctor_report as _doctor_report
from tensor_grep.cli import managed_runtime_upgrade as _managed_runtime_upgrade
from tensor_grep.cli import native_frontdoor as _native_frontdoor
from tensor_grep.cli._main_binding import _self
from tensor_grep.cli.investigation_options import (
    _note_late_rerank_degraded as _note_late_rerank_degraded,
)
from tensor_grep.cli.investigation_options import (
    _set_semantic_rank_fallback_reason as _set_semantic_rank_fallback_reason,
)
from tensor_grep.cli.native_download_stream import isolated_subprocess_environment
from tensor_grep.cli.prepare_service import _build_prepare_payload as _build_prepare_payload
from tensor_grep.cli.runtime_paths import _native_tg_version as _native_tg_version
from tensor_grep.cli.runtime_paths import _native_tg_version_matches as _native_tg_version_matches
from tensor_grep.cli.runtime_paths import inspect_native_tg_binary as inspect_native_tg_binary
from tensor_grep.cli.runtime_paths import (
    is_cross_domain_native_binary as is_cross_domain_native_binary,
)

# Re-exported, not used here: a front-door checksum test reads `main.native_frontdoor_metadata_path`.
from tensor_grep.cli.runtime_paths import (
    native_frontdoor_metadata_path as native_frontdoor_metadata_path,
)
from tensor_grep.cli.runtime_paths import resolve_native_tg_binary as resolve_native_tg_binary
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary as resolve_ripgrep_binary
from tensor_grep.cli.runtime_paths import (
    translate_path_for_windows_binary as translate_path_for_windows_binary,
)
from tensor_grep.io.scan_limits import (
    BROAD_WORKSPACE_MARKED_ROOT_CHILD_THRESHOLD,
    BROAD_WORKSPACE_PROJECT_CHILD_THRESHOLD,
    BROAD_WORKSPACE_PROJECT_MARKERS,
)

# perf (+10% campaign #6 / F2.4): import the 5 broad-scan-guard constants from the
# zero-dependency `tensor_grep.io.scan_limits` module directly, NOT from
# `tensor_grep.io.directory_scanner` (which does `from tensor_grep.core.config import
# SearchConfig` at its own module level -- SearchConfig transitively pulls in the stdlib
# `dataclasses`/`inspect` chain). This module-level import runs for every full-CLI command
# (--help, scan, test, ast-info, ...); these 5 names are plain frozensets/ints consumed only by
# the module-level broad-scan literals below, never SearchConfig itself, so there is no reason
# to pay for the heavier module merely to read 5 constants from it. `DirectoryScanner` itself is
# still imported lazily, function-local, at each call site that actually walks a tree (unchanged
# by this PR). See `tensor_grep.io.scan_limits`'s module docstring for the full rationale.

# Read this module object through late-bound
# attribute reads. A BARE call to a monkeypatched name resolves through THIS module's
# globals, welding the caller to this file -- move it and the test still passes while
# production runs the unpatched original. `_self.NAME(...)` resolves at CALL time.
# The two branches are load-bearing. At runtime only `sys.modules[__name__]` works (the
# module is mid-import, so importing itself by name would be circular), but that is typed
# `ModuleType`, whose `__getattr__` returns `Any` -- under a single-branch form every
# converted call returns Any and mypy raises `no-any-return` at each concrete-returning
# caller. The TYPE_CHECKING branch never executes; it exists so the checker resolves
# `_self` to this module and keeps every real signature.
# scripts/bare_call_ratchet.py pins the remaining bare-call count and fails if it grows.
# Re-exports from the modules split out of this file on 2026-08-20 (see
# cli/_main_binding.py). EVERY moved name is
# rebound here, not only the ones a scan can prove are read. The test suite patches many of
# them on `main` and the moved code reads them back through `_self`, so the patch target must
# not move with the code -- and tests reach them through local aliases, so 'nothing references
# it' would be a claim about the scan, not about the code. Rebinding all of them keeps
# `main.<name>` exactly the surface it was before the split. Plain assignment rather than
# `from ... import x as x` only because isort expands the aliased form to three lines each.

# --- from cli/ast_scan.py ----------------------------------------------------

# --- from cli/doctor_report.py -----------------------------------------------
_restart_session_daemon_after_upgrade = _doctor_report._restart_session_daemon_after_upgrade

# --- from cli/doctor_payload.py ----------------------------------------------

# --- from cli/native_frontdoor.py --------------------------------------------
_is_version_newer = _native_frontdoor._is_version_newer
_verify_target_python_tensor_grep_version = (
    _native_frontdoor._verify_target_python_tensor_grep_version
)

# --- from cli/windows_launcher.py --------------------------------------------

# backlog #1 : kept numerically in sync with
# repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT (raised 512 -> 2000 for routing accuracy -- a file past
# the old cap never entered the map, so edit-plan/agent/context-render/defs misrouted on repos
# >512 files). This is a SEPARATE literal (not an import) because it is this module's CLI-option
# default, shared across both ROUTING commands (edit-plan/agent/context-render/defs/source) and
# CALLER-SCAN commands (callers/refs/blast-radius/impact/blast-radius-plan). Raising it to 2000
# is safe for the caller-scan commands ONLY because repo_map.CALLER_SCAN_FILE_CEILING bounds
# their actual per-file scan work at 512 regardless of how large this default is -- the
# chokepoint, not a per-command repoint, is what keeps them fast.
_DEFAULT_AGENT_REPO_SCAN_LIMIT = 2000
_DEFAULT_BLAST_RADIUS_JSON_MAX_CALLERS = 25
_DEFAULT_BLAST_RADIUS_JSON_MAX_FILES = 25
# audit #96 (answer-first payloads): defs/refs/callers/impact's own DEDICATED tests-cap, wired
# on-by-default like blast-radius's --max-callers/--max-files precedent above (not an opt-in-only
# flag -- the audit's "95% payload filler" bug needs a default that actually fixes it).
_DEFAULT_SYMBOL_MAX_TESTS = 25
_DOCTOR_LSP_PROBE_TIMEOUT_SECONDS = 15.0
_DOCTOR_LSP_WINDOWS_PROBE_TIMEOUT_SECONDS = 15.0
_DOCTOR_LSP_PROBE_TIMEOUT_ENV = "TG_DOCTOR_LSP_PROBE_TIMEOUT_SECONDS"
_DOCTOR_SCHEMA_VERSION = 3
_DOCTOR_LSP_SCHEMA_VERSION = 2
_GUARDED_BROAD_SEARCH_ROOTS = {".claude", ".claude/context"}
_BROAD_GENERATED_SCAN_DIR_NAMES = {
    "__pycache__",
    ".claude",
    ".cache",
    ".cargo",
    ".git",
    ".gradle",
    ".mypy_cache",
    ".npm",
    ".nuget",
    ".pytest_cache",
    ".ruff_cache",
    ".rustup",
    ".tox",
    ".venv",
    "AppData",
    "artifacts",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "venv",
}
# Single source of truth: `io/directory_scanner.py` (item #154) -- keeps this file and
# `cli/bootstrap.py`'s front-door mirror from drifting out of sync.
_BROAD_WORKSPACE_PROJECT_CHILD_THRESHOLD = BROAD_WORKSPACE_PROJECT_CHILD_THRESHOLD
_BROAD_WORKSPACE_MARKED_ROOT_CHILD_THRESHOLD = BROAD_WORKSPACE_MARKED_ROOT_CHILD_THRESHOLD
_BROAD_WORKSPACE_PROJECT_MARKERS = BROAD_WORKSPACE_PROJECT_MARKERS
_GUARDED_BROAD_ROOT_RG_GLOBS = (
    "!context/**",
    "!**/context/**",
    "!node_modules/**",
    "!**/node_modules/**",
    "!__pycache__/**",
    "!**/__pycache__/**",
    "!dist/**",
    "!**/dist/**",
    "!build/**",
    "!**/build/**",
)


def _is_uv_tool_managed_python(executable: str) -> bool:
    return "/uv/tools/" in executable.replace("\\", "/").lower()


def _upgrade_attempts(package_spec: str) -> list[tuple[str, list[str]]]:
    from tensor_grep.cli.pip_isolation import config_blind_pip_command

    pip_cmd = config_blind_pip_command(
        sys.executable,
        [
            "install",
            "--upgrade",
            "--no-cache-dir",
            "--index-url",
            "https://pypi.org/simple",
            package_spec,
        ],
    )
    return [("pip", pip_cmd)]


def _run_upgrade(
    attempts: list[tuple[str, list[str]]],
) -> tuple[subprocess.CompletedProcess[str], str]:
    return _managed_runtime_upgrade.run_upgrade(attempts)


def upgrade() -> None:
    """Upgrade tensor-grep to the latest version published on PyPI."""
    import importlib.metadata

    def _looks_like_windows_self_update_lock(message: str) -> bool:
        lowered = message.lower()
        return (
            "winerror 32" in lowered
            or "os error 32" in lowered
            or "being used by another process" in lowered
        )

    def _schedule_windows_self_upgrade(
        attempts: list[tuple[str, list[str]]],
        expected_version: str,
        *,
        native_path: Path | None = None,
        native_assets: list[dict[str, str]] | None = None,
        bridge_paths: list[Path] | None = None,
        bridge_targets: list[dict[str, object]] | None = None,
        daemon_root: str | None = None,
    ) -> Path:
        import textwrap

        native_asset_payload = json.dumps(native_assets or [])
        targets = bridge_targets or [
            _self._capture_windows_bridge_target(path) for path in bridge_paths or []
        ]
        bridge_payload = json.dumps(targets)
        helper_code = textwrap.dedent(
            """
            import sys

            trusted_import_root = sys.argv.pop(1)
            sys.path.insert(0, trusted_import_root)

            import hashlib
            import json
            import ntpath
            import os
            import subprocess
            import time
            from pathlib import Path

            from tensor_grep.cli import session_daemon_winsec as winsec
            from tensor_grep.cli.native_download_stream import (
                download_bytes,
                isolated_subprocess_environment,
            )
            from tensor_grep.cli.native_frontdoor import _native_tg_version_from_verified_bytes
            from tensor_grep.cli.process_containment import run_contained_command
            from tensor_grep.cli.session_daemon import start_session_daemon
            from tensor_grep.cli.windows_launcher import (
                _capture_windows_write_target,
                _publish_windows_bridge_targets,
                _publish_windows_native_state,
                _publish_windows_write_target,
                _read_captured_windows_target,
                _unlink_captured_windows_target,
            )

            def _decode_utf8(raw, errors="strict"): return raw.decode("utf-8", errors=errors) if isinstance(raw, bytes) else raw or ""

            parent_pid = int(sys.argv[1])
            log_path = Path(sys.argv[2])
            attempts = json.loads(sys.argv[3])
            expected_version = sys.argv[4]
            native_path_arg = sys.argv[5]
            native_assets = json.loads(sys.argv[6])
            bridge_targets = json.loads(sys.argv[7])
            publication_targets = json.loads(sys.argv[8])
            daemon_root = sys.argv[9] if len(sys.argv) > 9 else ""
            native_path = Path(native_path_arg) if native_path_arg else None
            log_target = publication_targets["log"]
            if str(log_path) != log_target["path"]:
                raise RuntimeError("scheduled upgrade log path changed")

            helper_deadline = time.monotonic() + 120.0

            def _remaining_timeout(max_seconds=None):
                remaining = helper_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("scheduled upgrade exceeded its 120s deadline")
                return min(max_seconds, remaining) if max_seconds is not None else remaining

            def _write_log(message: str) -> None:
                _publish_windows_write_target(log_target, message.encode("utf-8"))

            parent_handle = winsec.open_process(parent_pid)
            if parent_handle is not None:
                try:
                    parent_wait_deadline = min(helper_deadline, time.monotonic() + 30.0)
                    while time.monotonic() < parent_wait_deadline:
                        remaining_ms = max(
                            1, int((parent_wait_deadline - time.monotonic()) * 1000)
                        )
                        if winsec.wait_process(parent_handle, min(100, remaining_ms)):
                            break
                finally:
                    winsec.close_handle(parent_handle)

            def _run_attempts() -> tuple[bool, str, str]:
                errors: list[str] = []
                for label, cmd in attempts:
                    try:
                        result = run_contained_command(
                            cmd,
                            check=True,
                            env=isolated_subprocess_environment(cmd[0]),
                            timeout=_remaining_timeout(),
                            require_full_tree=True,
                        )
                        output = "\\n".join(
                            part
                            for part in (
                                (result.stdout or "").strip(),
                                (result.stderr or "").strip(),
                            )
                            if part
                        )
                        return True, label, output
                    except FileNotFoundError as exc:
                        errors.append(f"{label}: {exc}")
                    except subprocess.CalledProcessError as exc:
                        stderr = (exc.stderr or "").strip()
                        stdout = (exc.stdout or "").strip()
                        combined = stderr or stdout or str(exc)
                        errors.append(f"{label}: {combined}")
                        if label == "pip" and "No module named pip" in combined:
                            try:
                                run_contained_command(
                                    [sys.executable, "-I", "-m", "ensurepip", "--upgrade"],
                                    check=True,
                                    env=isolated_subprocess_environment(sys.executable),
                                    timeout=_remaining_timeout(),
                                    require_full_tree=True,
                                )
                                result = run_contained_command(
                                    cmd,
                                    check=True,
                                    env=isolated_subprocess_environment(cmd[0]),
                                    timeout=_remaining_timeout(),
                                    require_full_tree=True,
                                )
                                output = "\\n".join(
                                    part
                                    for part in (
                                        (result.stdout or "").strip(),
                                        (result.stderr or "").strip(),
                                    )
                                    if part
                                )
                                return True, "pip+ensurepip", output
                            except FileNotFoundError as ensurepip_exc:
                                errors.append(f"ensurepip: {ensurepip_exc}")
                            except subprocess.CalledProcessError as ensurepip_exc:
                                ensure_stderr = (ensurepip_exc.stderr or "").strip()
                                ensure_stdout = (ensurepip_exc.stdout or "").strip()
                                errors.append(
                                    f"ensurepip: {ensure_stderr or ensure_stdout or str(ensurepip_exc)}"
                                )
                            except (subprocess.TimeoutExpired, TimeoutError):
                                errors.append(
                                    "ensurepip: scheduled upgrade exceeded its 120s deadline"
                                )
                                return False, "", "; ".join(errors)
                    except (subprocess.TimeoutExpired, TimeoutError):
                        errors.append(f"{label}: scheduled upgrade exceeded its 120s deadline")
                        return False, "", "; ".join(errors)
                return False, "", "; ".join(errors)

            def _verify_installed_version(expected_version: str) -> tuple[bool, str]:
                probe_code = (
                    "import importlib.metadata as m,sys; "
                    "sys.path.insert(0,sys.argv[1]); print(m.version('tensor-grep'))"
                )
                try:
                    result = run_contained_command(
                        [sys.executable, "-I", "-c", probe_code, trusted_import_root],
                        check=True,
                        env=isolated_subprocess_environment(sys.executable),
                        timeout=_remaining_timeout(),
                        require_full_tree=True,
                    )
                except FileNotFoundError as exc:
                    return False, f"post-upgrade verification failed: {exc}"
                except subprocess.CalledProcessError as exc:
                    stderr = _decode_utf8(exc.stderr, "replace").strip()
                    stdout = _decode_utf8(exc.stdout, "replace").strip()
                    combined = stderr or stdout or str(exc)
                    return False, f"post-upgrade verification failed: {combined}"
                except (subprocess.TimeoutExpired, TimeoutError):
                    return (
                        False,
                        "post-upgrade verification failed: scheduled upgrade exceeded its 120s deadline",
                    )
                try:
                    stdout = _decode_utf8(result.stdout)
                except UnicodeDecodeError:
                    return False, "post-upgrade verification returned invalid UTF-8 version output"
                version = stdout.strip().splitlines()
                if not version:
                    return False, "post-upgrade verification failed: no tensor-grep version reported"
                installed_version = version[-1].strip()
                if expected_version and installed_version != expected_version:
                    return (
                        False,
                        "post-upgrade verification failed: expected tensor-grep "
                        + expected_version
                        + " but target Python reports "
                        + installed_version,
                    )
                return True, installed_version

            def _version_bytes(data: bytes, path: Path) -> str:
                _remaining_timeout()
                return _native_tg_version_from_verified_bytes(data, path) or ""

            def _version_matches(version_text: str) -> bool:
                return bool(expected_version and expected_version in version_text)

            def _report_untrusted_path_launchers() -> str:
                if native_path is None:
                    return ""
                reported: list[str] = []
                seen: set[str] = set()
                for entry in os.environ.get("PATH", "").split(os.pathsep):
                    if not entry:
                        continue
                    expanded = os.path.expandvars(entry.strip().strip('"'))
                    windows_text = expanded.replace("/", "\\\\")
                    drive, _tail = ntpath.splitdrive(expanded)
                    if (
                        windows_text.startswith("\\\\")
                        or len(drive) != 2
                        or drive[1] != ":"
                        or not ntpath.isabs(expanded)
                    ):
                        continue
                    candidate = Path(os.path.abspath(Path(expanded) / "tg.exe"))
                    key = os.path.normcase(str(candidate))
                    native_key = os.path.normcase(os.path.abspath(native_path))
                    if key == native_key or key in seen:
                        continue
                    seen.add(key)
                    reported.append("- " + str(candidate))
                if not reported:
                    return ""
                return (
                    "WARNING: PATH tg.exe candidates were left unchanged and were not "
                    "executed. Review them manually if they shadow managed native tg.exe:\\n"
                    + "\\n".join(reported)
                )

            def _refresh_native_frontdoor_and_bridges() -> str:
                # publish the native front door and pre-authorized managed bridges after locked self-upgrade
                if not expected_version or native_path is None:
                    return ""

                messages: list[str] = []
                scheduled_native_target = publication_targets.get("native")
                metadata_target = publication_targets.get("metadata")
                staging_target = publication_targets.get("staging")
                if (
                    not isinstance(scheduled_native_target, dict)
                    or not isinstance(metadata_target, dict)
                    or not isinstance(staging_target, dict)
                ):
                    raise RuntimeError("scheduled native publication authorization is missing")
                if str(native_path) != scheduled_native_target["path"]:
                    raise RuntimeError("scheduled native publication path changed")
                current_native_target = _capture_windows_write_target(native_path)
                if current_native_target != scheduled_native_target:
                    raise RuntimeError("scheduled native publication target changed")
                native_bytes = (
                    _read_captured_windows_target(current_native_target)
                    if current_native_target.get("file_identity") is not None
                    else None
                )
                current_native_version = (
                    _version_bytes(native_bytes, native_path) if native_bytes is not None else ""
                )
                def _verify_bridge(bridge_path: Path) -> None:
                    if native_bytes is None:
                        raise RuntimeError("verified native tg bytes are unavailable")
                    bridge_version = _version_bytes(native_bytes, bridge_path)
                    if not _version_matches(bridge_version):
                        raise RuntimeError(
                            "refreshed PATH tensor-grep front-door copy reported "
                            + (bridge_version or "no version")
                            + " for "
                            + str(bridge_path)
                        )
                if not _version_matches(current_native_version):
                    if not native_assets:
                        raise RuntimeError(
                            "no release-native front-door asset is available for this platform"
                        )
                    errors: list[str] = []
                    download_deadline = helper_deadline
                    for _ in range(120):
                        if time.monotonic() >= download_deadline:
                            raise RuntimeError(
                                "native asset download exceeded its 120s deadline"
                            )
                        refreshed = False
                        for asset in native_assets:
                            url = asset.get("url", "")
                            flavor = asset.get("flavor", "unknown")
                            asset_name = asset.get("asset_name", "")
                            requested_flavor = asset.get("requested_flavor", "cpu")
                            try:
                                try:
                                    native_bytes = download_bytes(
                                        url,
                                        max_bytes=512 * 1024 * 1024,
                                        deadline=download_deadline,
                                        label="Native asset",
                                        request_timeout=30.0,
                                    )
                                except Exception as exc:
                                    errors.append(f"{flavor} asset unavailable: {exc}")
                                    continue
                                sha256 = asset.get("sha256", "")
                                if not sha256:
                                    errors.append(
                                        f"{flavor} asset has no published checksum; "
                                        "refusing to install unverified binary"
                                    )
                                    continue
                                actual_sha256 = hashlib.sha256(native_bytes).hexdigest().lower()
                                if actual_sha256 != sha256.lower():
                                    errors.append(
                                        f"{flavor} asset checksum mismatch "
                                        f"(expected {sha256}, got {actual_sha256})"
                                    )
                                    continue
                                _publish_windows_write_target(
                                    staging_target,
                                    native_bytes,
                                    refresh_authorization=True,
                                )
                                staging_path = Path(staging_target["path"])
                                temp_version = _version_bytes(native_bytes, staging_path)
                                if not _version_matches(temp_version):
                                    raise RuntimeError(
                                        "downloaded native tg front door reported "
                                        + (temp_version or "no version")
                                    )
                                current_native_target = _capture_windows_write_target(native_path)
                                if current_native_target != scheduled_native_target:
                                    raise RuntimeError(
                                        "scheduled native publication target changed"
                                    )
                                installed_native_version = [""]
                                metadata_bytes = (
                                    json.dumps(
                                        {
                                            "artifact": "tensor_grep_native_frontdoor_metadata",
                                            "asset_flavor": flavor,
                                            "asset_name": asset_name,
                                            "requested_asset_flavor": requested_flavor,
                                            "version": expected_version,
                                        },
                                        indent=2,
                                        sort_keys=True,
                                    )
                                    + "\\n"
                                ).encode("utf-8")
                                def _verify_native(path: Path) -> None:
                                    if (
                                        _capture_windows_write_target(path)
                                        != scheduled_native_target
                                    ):
                                        raise RuntimeError(
                                            "installed native publication target changed"
                                        )
                                    installed_native_version[0] = _version_bytes(
                                        native_bytes, path
                                    )
                                    if (
                                        _capture_windows_write_target(path)
                                        != scheduled_native_target
                                    ):
                                        raise RuntimeError(
                                            "installed native publication target changed"
                                        )
                                    if not _version_matches(installed_native_version[0]):
                                        raise RuntimeError(
                                            "installed native tg front door reported "
                                            + (installed_native_version[0] or "no version")
                                        )
                                refreshed_bridges = [
                                    str(path)
                                    for path in _publish_windows_native_state(
                                        scheduled_native_target,
                                        native_bytes,
                                        bridge_targets,
                                        _verify_native,
                                        _verify_bridge,
                                        metadata_target=metadata_target,
                                        metadata_bytes=metadata_bytes,
                                    )
                                ]
                                messages.append(
                                    "Native tg front-door refresh completed.\\n"
                                    + "Verified "
                                    + installed_native_version[0]
                                    + ".\\nNative asset flavor: "
                                    + flavor
                                    + "."
                                )
                                if refreshed_bridges:
                                    messages.append(
                                        "Refreshed PATH tensor-grep front-door copies:\\n"
                                        + "\\n".join(refreshed_bridges)
                                    )
                                refreshed = True
                                break
                            except Exception as exc:
                                errors.append(str(exc))
                            finally:
                                if staging_target.get("file_identity") is not None:
                                    _unlink_captured_windows_target(staging_target)
                                    staging_target["file_identity"] = None
                                    staging_target["size"] = None
                        if refreshed:
                            break
                        remaining = download_deadline - time.monotonic()
                        if remaining <= 0:
                            raise RuntimeError(
                                "native asset download exceeded its 120s deadline"
                            )
                        time.sleep(min(0.5, remaining))
                    else:
                        raise RuntimeError(
                            "native tg front-door refresh failed: " + "; ".join(errors[-10:])
                        )
                else:
                    native_bytes = _read_captured_windows_target(current_native_target)
                    refreshed_bridges = [
                        str(path)
                        for path in _publish_windows_bridge_targets(
                            bridge_targets, native_bytes, _verify_bridge
                        )
                    ]
                    if refreshed_bridges:
                        messages.append(
                            "Refreshed PATH tensor-grep front-door copies:\\n"
                            + "\\n".join(refreshed_bridges)
                        )
                report_payload = _report_untrusted_path_launchers()
                if report_payload:
                    messages.append(report_payload)
                return "\\n".join(messages)

            def _restart_session_daemon_after_upgrade() -> str:
                if not daemon_root:
                    return ""
                try:
                    _remaining_timeout(30)
                    started = start_session_daemon(daemon_root)
                    _remaining_timeout()
                    if (
                        started.get("running") is not True
                        or type(started.get("pid")) is not int
                        or started["pid"] <= 0
                        or not started.get("host")
                        or type(started.get("port")) is not int
                        or started["port"] <= 0
                    ):
                        raise RuntimeError("daemon start returned no live identity receipt")
                    return (
                        "Session daemon restarted after scheduled upgrade for "
                        + daemon_root
                        + " (pid "
                        + str(started["pid"])
                        + ")."
                    )
                except Exception as exc:
                    return (
                        "WARNING: session daemon was running before scheduled upgrade but "
                        "restart failed for "
                        + daemon_root
                        + ": "
                        + str(exc)
                    )

            ok, method, payload = _run_attempts()
            if ok:
                verified, version = _verify_installed_version(expected_version)
                if not verified:
                    _write_log("Scheduled tensor-grep upgrade failed.\\n" + version)
                    raise SystemExit(1)
                try:
                    native_payload = _refresh_native_frontdoor_and_bridges()
                except Exception as exc:
                    _write_log(
                        "Scheduled tensor-grep upgrade failed.\\n"
                        + "post-upgrade native front-door refresh failed: "
                        + str(exc)
                    )
                    raise SystemExit(1)
                text = "Scheduled tensor-grep upgrade completed via " + method + "."
                text += "\\nVerified tensor-grep " + version + "."
                if native_payload:
                    text += "\\n" + native_payload
                daemon_payload = _restart_session_daemon_after_upgrade()
                if daemon_payload:
                    text += "\\n" + daemon_payload
                if payload:
                    text += "\\n" + payload
                _write_log(text)
                raise SystemExit(0)

            _write_log("Scheduled tensor-grep upgrade failed.\\n" + payload)
            raise SystemExit(1)
            """
        ).strip()

        from tensor_grep.cli import session_daemon_winsec as winsec

        log_path = _self._windows_trusted_log_path("upgrade")
        publication_targets: dict[str, object] = {
            "log": _self._capture_new_windows_write_target(log_path, create_parents=True)
        }
        if native_path is not None:
            publication_targets.update({
                "native": _self._capture_windows_write_target(native_path, create_parents=True),
                "metadata": _self._capture_windows_write_target(
                    native_path.with_name("tg-native-metadata.json"),
                    create_parents=True,
                ),
                "staging": _self._capture_new_windows_write_target(
                    native_path.with_name(f"{native_path.name}.download-{uuid4().hex}")
                ),
            })
        publication_payload = json.dumps(publication_targets)
        trusted_import_root = str(Path(__file__).resolve().parents[3])
        flag_candidates = winsec.detached_windows_creationflag_candidates()
        for index, creationflags in enumerate(flag_candidates):
            try:
                subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        helper_code,
                        trusted_import_root,
                        str(os.getpid()),
                        str(log_path),
                        json.dumps(attempts),
                        expected_version,
                        str(native_path) if native_path is not None else "",
                        native_asset_payload,
                        bridge_payload,
                        publication_payload,
                        daemon_root or "",
                    ],
                    cwd=str(Path(sys.executable).parent),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=creationflags,
                    env=isolated_subprocess_environment(sys.executable),
                )
                break
            except OSError as exc:
                if index + 1 < len(flag_candidates) and getattr(exc, "winerror", None) == 5:
                    continue
                raise
        return log_path

    def _installed_version() -> str | None:
        try:
            return importlib.metadata.version("tensor-grep")
        except importlib.metadata.PackageNotFoundError:
            return None

    typer.echo("Upgrading tensor-grep to the latest version...")

    try:
        daemon_snapshot = _self._upgrade_running_session_daemon_snapshot()
        previous_version = _installed_version()
        latest_version = _self._latest_pypi_tensor_grep_version()
        exact_latest_requested = False
        if latest_version is not None and (
            previous_version is None
            or latest_version == previous_version
            or _is_version_newer(latest_version, previous_version)
        ):
            package_spec = f"tensor-grep=={latest_version}"
            exact_latest_requested = True
        else:
            package_spec = "tensor-grep"
        attempts = _upgrade_attempts(package_spec)
        if _managed_runtime_upgrade.handle_managed_windows_upgrade(
            sys.executable, previous_version, latest_version, package_spec, daemon_snapshot
        ):
            return
        if (
            previous_version is not None
            and latest_version is not None
            and previous_version == latest_version
        ):
            native_path = _self._managed_native_frontdoor_path()
            if native_path is not None and native_path.is_file():
                installed_native = _self._native_tg_version(native_path)
                if _self._native_tg_version_matches(previous_version, installed_native):
                    typer.echo(
                        f"tensor-grep is already at the latest PyPI version ({previous_version})."
                    )
                    return
        result, method = _self._run_upgrade(attempts)
        current_version = _verify_target_python_tensor_grep_version(sys.executable)
        if (
            exact_latest_requested
            and latest_version is not None
            and current_version != latest_version
        ):
            raise RuntimeError(
                "post-upgrade verification failed: expected tensor-grep "
                f"{latest_version} from PyPI but target Python reports {current_version}"
            )
        native_refresh_message = _self._refresh_managed_native_frontdoor(current_version)
        output = "\n".join(
            part for part in ((result.stdout or "").strip(), (result.stderr or "").strip()) if part
        )
        if (
            latest_version is not None
            and current_version == previous_version
            and current_version == latest_version
        ):
            typer.echo(f"tensor-grep is already at the latest PyPI version ({current_version}).")
        elif current_version == previous_version:
            if latest_version is None:
                typer.echo(
                    "tensor-grep install completed, but the latest PyPI version could not be "
                    f"verified; installed version is {current_version}."
                )
            elif _is_version_newer(current_version, latest_version):
                typer.echo(
                    f"tensor-grep {current_version} is installed; PyPI metadata reported "
                    f"{latest_version}, so no downgrade was attempted."
                )
            elif "Requirement already satisfied" in output:
                typer.echo(f"tensor-grep is already installed ({current_version}).")
            else:
                typer.echo(f"tensor-grep remains installed at {current_version}.")
        else:
            typer.echo(f"Successfully upgraded tensor-grep via {method}!")
            if output:
                typer.echo(output)
        if native_refresh_message:
            typer.echo(native_refresh_message)
        daemon_restart_message = _restart_session_daemon_after_upgrade(daemon_snapshot)
        if daemon_restart_message:
            typer.echo(daemon_restart_message)

    except RuntimeError as e:
        if isinstance(e, _managed_runtime_upgrade.ManagedWindowsUpgradeError):
            _managed_runtime_upgrade.exit_managed_upgrade_error(e)
        if _looks_like_windows_self_update_lock(str(e)):
            previous_version = _installed_version()
            latest_version = _self._latest_pypi_tensor_grep_version()
            expected_version = ""
            if latest_version is not None and (
                previous_version is None
                or latest_version == previous_version
                or _is_version_newer(latest_version, previous_version)
            ):
                package_spec = f"tensor-grep=={latest_version}"
                expected_version = latest_version
            else:
                package_spec = "tensor-grep"
            native_path = _self._managed_native_frontdoor_path_from_env()
            path_order_message = (
                _self._ensure_windows_managed_native_first_on_path(native_path)
                if native_path is not None
                else None
            )
            if expected_version:
                # Audit HIGH (2026-06-28): embed the expected sha256 into each payload
                # entry on the parent side so the detached helper can verify each
                # download WITHOUT importing main.py.  Fail-closed: skip any candidate
                # whose sha256 can't be resolved; refuse to schedule if none remain.
                _native_checksums = _self._fetch_native_frontdoor_checksums(expected_version)
                if _native_checksums is None:
                    raise RuntimeError(
                        "release-native front-door asset refresh refused: could not fetch "
                        f"CHECKSUMS.txt for v{expected_version}; refusing to schedule "
                        "an unverified native binary refresh"
                    ) from None
                native_assets = []
                for _cand, _url in _self._native_frontdoor_download_candidates(expected_version):
                    _sha256 = _self._expected_asset_sha256(_native_checksums, _cand.asset_name)
                    if _sha256 is None:
                        continue
                    native_assets.append({
                        "url": _url,
                        "flavor": _cand.flavor,
                        "asset_name": _cand.asset_name,
                        "requested_flavor": _self._requested_native_frontdoor_flavor(),
                        "sha256": _sha256,
                    })
                if not native_assets:
                    raise RuntimeError(
                        "no release-native front-door asset is available for this platform"
                    ) from None
            else:
                native_assets = []
            bridge_targets: list[dict[str, object]] = []
            bridge_paths = []
            if expected_version and native_path is not None:
                bridge_paths = _self._windows_stale_tensor_grep_com_bridges(
                    expected_version,
                    native_path,
                    bridge_targets=bridge_targets,
                )
            log_path = _schedule_windows_self_upgrade(
                _upgrade_attempts(package_spec),
                expected_version,
                native_path=native_path,
                native_assets=native_assets,
                bridge_paths=bridge_paths,
                bridge_targets=bridge_targets,
                daemon_root=(
                    str(daemon_snapshot.get("root"))
                    if isinstance(daemon_snapshot, dict) and daemon_snapshot.get("root")
                    else None
                ),
            )
            typer.echo(
                "Windows is still using tg.exe, so the upgrade was scheduled in the background."
            )
            typer.echo("Wait a few seconds, then run `tg --version` again.")
            typer.echo(f"Upgrade log: {log_path}")
            if path_order_message:
                typer.echo(path_order_message)
            return
        typer.echo("Error occurred while upgrading tensor-grep.", err=True)
        typer.echo(str(e), err=True)
        sys.exit(1)


def register(app: typer.Typer) -> None:
    app.command()(upgrade)
