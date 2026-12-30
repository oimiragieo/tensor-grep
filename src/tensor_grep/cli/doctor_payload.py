"""`tg doctor`'s payload assembly and text renderer.

`_build_doctor_payload` calls the whole
`_doctor_*` probe family in `cli/doctor_report.py` and shapes the JSON envelope;
`_render_doctor_payload` turns that envelope into the human-readable report. Nothing in
`doctor_report.py` calls back into this module, so the dependency runs one way.

`_self` is `cli/main.py`'s module object, imported from `cli/_main_binding` -- read that
module's docstring before adding a bare cross-module reference.
"""

import ast
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

from tensor_grep.cli._main_binding import _self as _self
from tensor_grep.cli.doctor_launcher_probe import (
    strip_windows_extended_prefix as _strip_windows_extended_prefix,
)
from tensor_grep.cli.doctor_report import (
    _FAST_CANDIDATE_VERSION_CACHE as _FAST_CANDIDATE_VERSION_CACHE,
)
from tensor_grep.cli.doctor_report import (
    _doctor_apply_lsp_missing_component_remediation as _doctor_apply_lsp_missing_component_remediation,
)
from tensor_grep.cli.doctor_report import (
    _doctor_apply_lsp_workspace_warnings as _doctor_apply_lsp_workspace_warnings,
)
from tensor_grep.cli.doctor_report import (
    _doctor_ast_cache_status as _doctor_ast_cache_status,
)
from tensor_grep.cli.doctor_report import (
    _doctor_ast_grep_status as _doctor_ast_grep_status,
)
from tensor_grep.cli.doctor_report import (
    _doctor_dense_model_status as _doctor_dense_model_status,
)
from tensor_grep.cli.doctor_report import (
    _doctor_fresh_shell_path_tg_candidates as _doctor_fresh_shell_path_tg_candidates,
)
from tensor_grep.cli.doctor_report import (
    _doctor_gpu_search_runtime_probe as _doctor_gpu_search_runtime_probe,
)
from tensor_grep.cli.doctor_report import (
    _doctor_gpu_status as _doctor_gpu_status,
)
from tensor_grep.cli.doctor_report import (
    _doctor_installation_health as _doctor_installation_health,
)
from tensor_grep.cli.doctor_report import (
    _doctor_installed_behind_pypi as _doctor_installed_behind_pypi,
)
from tensor_grep.cli.doctor_report import (
    _doctor_installed_version as _doctor_installed_version,
)
from tensor_grep.cli.doctor_report import (
    _doctor_lsp_probe_timeout_seconds as _doctor_lsp_probe_timeout_seconds,
)
from tensor_grep.cli.doctor_report import (
    _doctor_lsp_provider_statuses as _doctor_lsp_provider_statuses,
)
from tensor_grep.cli.doctor_report import (
    _doctor_lsp_providers_by_language as _doctor_lsp_providers_by_language,
)
from tensor_grep.cli.doctor_report import (
    _doctor_mcp_stdio_launcher_warning as _doctor_mcp_stdio_launcher_warning,
)
from tensor_grep.cli.doctor_report import (
    _doctor_native_frontdoor_flavor_mismatch_note as _doctor_native_frontdoor_flavor_mismatch_note,
)
from tensor_grep.cli.doctor_report import (
    _doctor_native_tg_binary_kind as _doctor_native_tg_binary_kind,
)
from tensor_grep.cli.doctor_report import (
    _doctor_path_tg_candidates as _doctor_path_tg_candidates,
)
from tensor_grep.cli.doctor_report import (
    _doctor_path_tg_launcher_warning as _doctor_path_tg_launcher_warning,
)
from tensor_grep.cli.doctor_report import (
    _doctor_python_subprocess_path_tg_candidate as _doctor_python_subprocess_path_tg_candidate,
)
from tensor_grep.cli.doctor_report import (
    _doctor_resident_worker_status as _doctor_resident_worker_status,
)
from tensor_grep.cli.doctor_report import (
    _doctor_route_version_matches as _doctor_route_version_matches,
)
from tensor_grep.cli.doctor_report import (
    _doctor_rust_binary_remediation as _doctor_rust_binary_remediation,
)
from tensor_grep.cli.doctor_report import (
    _doctor_rust_binary_version as _doctor_rust_binary_version,
)
from tensor_grep.cli.doctor_report import (
    _doctor_rust_binary_version_matches as _doctor_rust_binary_version_matches,
)
from tensor_grep.cli.doctor_report import (
    _doctor_rust_binary_version_status as _doctor_rust_binary_version_status,
)
from tensor_grep.cli.doctor_report import (
    _doctor_rust_binary_warning as _doctor_rust_binary_warning,
)
from tensor_grep.cli.doctor_report import (
    _doctor_rust_core_extension_available as _doctor_rust_core_extension_available,
)
from tensor_grep.cli.doctor_report import (
    _doctor_session_daemon_status as _doctor_session_daemon_status,
)
from tensor_grep.cli.doctor_report import (
    _doctor_shadow_launchers as _doctor_shadow_launchers,
)
from tensor_grep.cli.doctor_report import (
    _doctor_shell_escaping_guidance as _doctor_shell_escaping_guidance,
)
from tensor_grep.cli.doctor_report import (
    _doctor_skipped_native_tg_binaries as _doctor_skipped_native_tg_binaries,
)
from tensor_grep.cli.doctor_report import (
    _doctor_tg_foreign_warning as _doctor_tg_foreign_warning,
)
from tensor_grep.cli.doctor_report import (
    _doctor_tg_launcher_kind as _doctor_tg_launcher_kind,
)
from tensor_grep.cli.doctor_report import (
    _doctor_tg_version_looks_like_tensor_grep as _doctor_tg_version_looks_like_tensor_grep,
)

# Cross-module reads back into the head half of the split. These are NOT patched on
# `main`, so a direct import is correct -- anything the test suite patches is reached
# through `_self` instead.
from tensor_grep.cli.doctor_report import (
    evaluate_doctor_dyno_promotion_status as _evaluate_doctor_dyno_promotion_status,
)
from tensor_grep.cli.doctor_report import (
    evaluate_lsp_warm_pool_proof as _evaluate_lsp_warm_pool_proof,
)
from tensor_grep.cli.managed_runtime_activation import failed_activation_warning
from tensor_grep.cli.version_info import (
    native_embeddings_ready as _native_embeddings_ready,
)
from tensor_grep.io.trusted_paths import keep_distrusting


def _normalize_managed_dir_key(path: Path) -> str:
    try:
        normalized = str(path.expanduser().resolve())
    except OSError:
        normalized = str(path.expanduser())
    normalized = normalized.replace("\\", "/").rstrip("/")
    if sys.platform.startswith("win") or (len(normalized) >= 2 and normalized[1] == ":"):
        return normalized.lower()
    return normalized


def _normalize_bridge_version_token(version_text: str) -> str:
    cleaned = version_text.strip()
    lowered = cleaned.lower()
    for prefix in ("tensor-grep ", "tg "):
        if lowered.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            break
    return cleaned.lstrip("vV").strip().lower()


def _doctor_stale_managed_bridges(
    candidates: list[dict[str, str | None]],
    *,
    installed_version: str,
    native_tg_binary: Path | None = None,
) -> list[dict[str, str | None]]:
    """Return managed tg.exe/tg bridges in PATH candidates whose reported tensor-grep version
    disagrees with the active installed_version (e.g. a stale ~/.local/bin/tg.exe left at
    tg 2.1.5 while active is 2.1.6).
    """
    home = Path.home()
    managed_home_bin = _normalize_managed_dir_key(home / ".tensor-grep" / "bin")

    expected_token = _normalize_bridge_version_token(installed_version)
    stale: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for candidate in candidates:
        raw_path = candidate.get("path")
        raw_version = candidate.get("version")
        if not isinstance(raw_path, str) or not raw_path:
            continue
        if not isinstance(raw_version, str) or not _doctor_tg_version_looks_like_tensor_grep(
            raw_version
        ):
            continue
        normalized_slashes = raw_path.replace("\\", "/")
        leaf_name = normalized_slashes.rsplit("/", 1)[-1].lower()
        if leaf_name not in {"tg.exe", "tg"}:
            continue
        candidate_path = Path(raw_path)
        parent_key = _normalize_managed_dir_key(candidate_path.parent)
        has_marker = "\x00" not in raw_path and Path(f"{raw_path}.tensor-grep-bridge").is_file()
        if parent_key != managed_home_bin and not has_marker:
            continue
        version_match = _doctor_route_version_matches(installed_version, raw_version)
        if version_match is True:
            continue
        if version_match is None:
            candidate_token = _normalize_bridge_version_token(raw_version)
            if not candidate_token or candidate_token == expected_token:
                continue
        dedupe_key = (
            normalized_slashes.lower()
            if (sys.platform.startswith("win") or (len(raw_path) >= 2 and raw_path[1] == ":"))
            else normalized_slashes
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        stale.append({
            "path": raw_path,
            "version": raw_version,
            "expected_version": installed_version,
            "kind": _doctor_tg_launcher_kind(raw_path, raw_version),
        })
    return stale


def _doctor_stale_managed_bridges_warning(
    stale_managed_bridges: list[dict[str, str | None]],
    *,
    installed_version: str,
) -> str | None:
    if not stale_managed_bridges:
        return None
    formatted = ", ".join(
        f"{_strip_windows_extended_prefix(str(bridge.get('path') or ''))} "
        f"({bridge.get('version') or 'unknown'})"
        for bridge in stale_managed_bridges
    )
    return (
        "stale managed tg bridges detected (older or mismatched vs active install "
        f"{installed_version}): {formatted}. Clients pinning these paths may run an older "
        "version; refresh or remove the stale managed launchers."
    )


def _doctor_dense_routing_status() -> dict[str, Any]:
    from tensor_grep.core.retrieval_dense import dense_routing_status

    return dense_routing_status()


def _doctor_tg_foreign_remediation(
    *,
    foreign_path: str | None,
    candidates: list[dict[str, str | None]],
) -> str | None:
    if not foreign_path:
        return None
    managed_path = next(
        (
            c.get("path")
            for c in candidates
            if _doctor_tg_launcher_kind(c.get("path"), c.get("version"))
            in {"managed-native", "managed-native-broken"}
        ),
        None,
    )
    managed_dir = Path(managed_path).parent if managed_path else Path("~/.tensor-grep/bin")
    foreign_dir = Path(foreign_path).parent
    try:
        m_s, f_s = str(managed_dir.expanduser().resolve()), str(foreign_dir.expanduser().resolve())
    except OSError:
        m_s, f_s = str(managed_dir.expanduser()), str(foreign_dir.expanduser())
    same_dir = (m_s.lower() == f_s.lower()) if sys.platform.startswith("win") else (m_s == f_s)
    if same_dir or _doctor_tg_launcher_kind(foreign_path, None) == "managed-native-broken":
        return (
            f"Managed native launcher at {foreign_path} failed `--version` verification. "
            f"Run '{foreign_path} --version' to inspect stderr (such as selector ACL errors) "
            "and reset ACLs or reinstall the managed launcher."
        )
    return (
        f"Move {managed_dir} earlier in PATH than {foreign_dir}, or rename the foreign tg "
        "command outside tensor-grep. If the foreign directory comes from Machine PATH, "
        "User PATH repair cannot outrank it. Tensor-grep will not execute or change the "
        "PATH-discovered launcher; rename it manually only when you own it."
    )


def _exit_if_unreachable(path: str, config: str | None) -> None:
    """Exit 2 with the reason when ``path`` or ``config`` is there but cannot be followed."""
    names = [path]
    if config:
        named = os.path.join(path, config)
        if config != "sgconfig.yml" or os.path.lexists(named):
            names.append(named)
    for name in names:
        try:
            os.stat(name)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as exc:
            print(f"Error: cannot access {name}: {exc.strerror}", file=sys.stderr)
            raise SystemExit(2) from exc


def _build_doctor_payload(
    path: str, config: str | None = None, *, with_lsp: bool, fast: bool = False
) -> dict[str, Any]:
    _exit_if_unreachable(path, config)
    root = Path(path).resolve()
    from tensor_grep.cli import runtime_paths
    from tensor_grep.cli.checkout_environment import diagnose_checkout_environment
    from tensor_grep.cli.repair_env import editable_install_points_at

    # Preserve `_self` late-binding whenever `cli.main` is already loaded (e.g. unit tests
    # patching `tensor_grep.cli.main.*` or full-CLI invocations), while avoiding a cold 500ms+
    # import of `cli.main` and ML/AST routers during `tg doctor --fast`.
    main_loaded = "tensor_grep.cli.main" in sys.modules
    doctor_schema_version = _self._DOCTOR_SCHEMA_VERSION if main_loaded else 3
    doctor_lsp_schema_version = _self._DOCTOR_LSP_SCHEMA_VERSION if main_loaded else 2
    lsp_probe_timeout_env = (
        _self._DOCTOR_LSP_PROBE_TIMEOUT_ENV
        if main_loaded
        else "TG_DOCTOR_LSP_PROBE_TIMEOUT_SECONDS"
    )

    checkout_environment = diagnose_checkout_environment(root)
    if config:
        config_p = Path(config)
        named_config = config_p if config_p.is_absolute() else root / config_p
        resolved_config = config_p if config_p.is_absolute() else named_config.resolve()
        if os.path.lexists(named_config):  # the root moves to the config: keep both names
            keep_distrusting(path)
            keep_distrusting(named_config)
        root = resolved_config.parent
    else:
        resolved_config = root / "sgconfig.yml"
    native_tg_binary_error = None
    try:
        native_tg_binary = (
            _self.resolve_native_tg_binary()
            if main_loaded
            else runtime_paths.resolve_native_tg_binary()
        )
    except FileNotFoundError as exc:  # a refused or missing override: report it and carry on
        native_tg_binary, native_tg_binary_error = None, str(exc)
    env_keys = [
        "TG_NATIVE_TG_BINARY",
        "TG_FORCE_CPU",
        "TG_RESIDENT_AST",
        "TG_RUST_FIRST_SEARCH",
        "TG_RUST_EARLY_RG",
        "TG_RUST_EARLY_POSITIONAL_RG",
        "TENSOR_GREP_LSP_REQUEST_TIMEOUT_SECONDS",
        "TENSOR_GREP_LSP_INITIALIZE_TIMEOUT_SECONDS",
        "TENSOR_GREP_LSP_OPERATION_BUDGET_SECONDS",
        lsp_probe_timeout_env,
    ]
    installed_version = (
        _self._doctor_installed_version() if main_loaded else _doctor_installed_version()
    )

    source_version = runtime_paths._read_project_version_fallback()
    if source_version == "0.0.0":
        checkout_source_version = checkout_environment.get("source_version")
        if isinstance(checkout_source_version, str) and checkout_source_version:
            source_version = checkout_source_version
    python_package_version_status = "ok"
    if source_version != "0.0.0" and source_version != installed_version:
        # Fail-closed provenance: only an editable install of THIS checkout is "stale_editable".
        is_editable, _ = editable_install_points_at(runtime_paths._repo_root())
        python_package_version_status = "stale_editable" if is_editable else "version_mismatch"
    # NIT-1 + MF-2 (#172): compute rust_binary_version BEFORE the inspect_native_tg_binary call
    # (it used to be computed after) so it can be threaded through as version_text below --
    # inspect_native_tg_binary's own internal _native_tg_version call would otherwise spawn a
    # SECOND `tg --version` subprocess against the identical native_tg_binary that this line
    # already spawned one for.
    rust_binary_version = (
        _self._doctor_rust_binary_version(native_tg_binary)
        if main_loaded
        else _doctor_rust_binary_version(native_tg_binary)
    )
    # P0-2 (#171): surface the native-frontdoor flavor metadata that inspect_native_tg_binary
    # already computes (merging installed-vs-requested asset flavor) -- until now this was only
    # consumed by benchmarks/run_benchmarks.py and benchmarks/run_gpu_native_benchmarks.py, so
    # `tg doctor` had no way to tell a caller "you asked for nvidia but got cpu" without them
    # reaching for a benchmark script. Empty dict (no keys) for no binary / no metadata file (an
    # in-tree dev build never writes tg-native-metadata.json), so every lookup below is a safe
    # `.get(...)` returning None.
    inspect_fn = (
        _self.inspect_native_tg_binary if main_loaded else runtime_paths.inspect_native_tg_binary
    )
    native_frontdoor_inspection = (
        inspect_fn(
            native_tg_binary,
            expected_version=installed_version,
            version_text=rust_binary_version,
        )
        if native_tg_binary is not None
        else {}
    )
    native_frontdoor_flavor = native_frontdoor_inspection.get("native_frontdoor_flavor")
    native_frontdoor_requested_flavor = native_frontdoor_inspection.get(
        "native_frontdoor_requested_flavor"
    )
    native_tg_binary_kind = _doctor_native_tg_binary_kind(native_tg_binary)
    rust_binary_version_matches = _doctor_rust_binary_version_matches(
        installed_version,
        rust_binary_version,
    )
    rust_binary_version_status = _doctor_rust_binary_version_status(
        native_tg_binary_kind=native_tg_binary_kind,
        rust_binary_version=rust_binary_version,
        rust_binary_version_matches=rust_binary_version_matches,
    )
    skipped_native_tg_binaries = (
        _self._doctor_skipped_native_tg_binaries
        if main_loaded
        else _doctor_skipped_native_tg_binaries
    )(
        installed_version,
        native_tg_binary,
    )
    if native_tg_binary is None and any(
        candidate.get("version_status") == "stale" for candidate in skipped_native_tg_binaries
    ):
        rust_binary_version_status = "stale-skipped"
    rust_core_extension_available = (
        _self._doctor_rust_core_extension_available()
        if main_loaded
        else _doctor_rust_core_extension_available()
    )
    cache_token = _FAST_CANDIDATE_VERSION_CACHE.set({}) if fast else None
    try:
        path_tg_candidates = (
            _self._doctor_path_tg_candidates() if main_loaded else _doctor_path_tg_candidates()
        )
        path_tg_first_raw_version = (
            path_tg_candidates[0].get("version") if path_tg_candidates else None
        )
        path_tg_first_version = (
            str(path_tg_first_raw_version) if path_tg_first_raw_version is not None else None
        )
        path_tg_first_path = str(path_tg_candidates[0].get("path")) if path_tg_candidates else None
        path_tg_first_launcher_kind = _doctor_tg_launcher_kind(
            path_tg_first_path,
            path_tg_first_version,
        )
        fresh_shell_path_tg_candidates = (
            _self._doctor_fresh_shell_path_tg_candidates()
            if main_loaded
            else _doctor_fresh_shell_path_tg_candidates()
        )
        fresh_shell_path_tg_first_raw_version = (
            fresh_shell_path_tg_candidates[0].get("version")
            if fresh_shell_path_tg_candidates
            else None
        )
        fresh_shell_path_tg_first_version = (
            str(fresh_shell_path_tg_first_raw_version)
            if fresh_shell_path_tg_first_raw_version is not None
            else None
        )
        fresh_shell_path_tg_first_path = (
            str(fresh_shell_path_tg_candidates[0].get("path"))
            if fresh_shell_path_tg_candidates
            else None
        )
        fresh_shell_path_tg_first_launcher_kind = _doctor_tg_launcher_kind(
            fresh_shell_path_tg_first_path,
            fresh_shell_path_tg_first_version,
        )
        python_subprocess_path_tg_first = (
            _self._doctor_python_subprocess_path_tg_candidate()
            if main_loaded
            else _doctor_python_subprocess_path_tg_candidate()
        )
    finally:
        if cache_token is not None:
            _FAST_CANDIDATE_VERSION_CACHE.reset(cache_token)
    python_subprocess_path_tg_first_raw_version = (
        python_subprocess_path_tg_first.get("version") if python_subprocess_path_tg_first else None
    )
    python_subprocess_path_tg_first_version = (
        str(python_subprocess_path_tg_first_raw_version)
        if python_subprocess_path_tg_first_raw_version is not None
        else None
    )
    python_subprocess_path_tg_first_path = (
        str(python_subprocess_path_tg_first.get("path"))
        if python_subprocess_path_tg_first
        else None
    )
    python_subprocess_path_tg_first_launcher_kind = _doctor_tg_launcher_kind(
        python_subprocess_path_tg_first_path,
        python_subprocess_path_tg_first_version,
    )
    path_tg_foreign_warning = (
        None
        if path_tg_first_launcher_kind == "managed-native-broken"
        else _doctor_tg_foreign_warning(
            label="PATH",
            path=path_tg_first_path,
            version=path_tg_first_version,
            expected_version=installed_version,
        )
    )
    fresh_shell_path_tg_foreign_warning = (
        None
        if fresh_shell_path_tg_first_launcher_kind == "managed-native-broken"
        else _doctor_tg_foreign_warning(
            label="fresh-shell PATH",
            path=fresh_shell_path_tg_first_path,
            version=fresh_shell_path_tg_first_version,
            expected_version=installed_version,
        )
    )
    python_subprocess_path_tg_foreign_warning = (
        None
        if python_subprocess_path_tg_first_launcher_kind == "managed-native-broken"
        else _doctor_tg_foreign_warning(
            label="Python subprocess PATH",
            path=python_subprocess_path_tg_first_path,
            version=python_subprocess_path_tg_first_version,
            expected_version=installed_version,
        )
    )
    python_subprocess_remediation_candidates: list[dict[str, str | None]] = []
    if python_subprocess_path_tg_first is not None:
        python_subprocess_remediation_candidates.append(python_subprocess_path_tg_first)
    python_subprocess_remediation_candidates.extend(path_tg_candidates)
    python_subprocess_remediation_candidates.extend(fresh_shell_path_tg_candidates)
    mcp_stdio_launchers = [
        ("PATH", path_tg_first_launcher_kind, path_tg_first_path),
        (
            "fresh-shell PATH",
            fresh_shell_path_tg_first_launcher_kind,
            fresh_shell_path_tg_first_path,
        ),
        (
            "Python subprocess PATH",
            python_subprocess_path_tg_first_launcher_kind,
            python_subprocess_path_tg_first_path,
        ),
    ]
    for label, candidates in (
        ("PATH candidate", path_tg_candidates),
        ("fresh-shell PATH candidate", fresh_shell_path_tg_candidates),
    ):
        for index, candidate in enumerate(candidates, start=1):
            candidate_path = candidate.get("path")
            candidate_version = candidate.get("version")
            mcp_stdio_launchers.append((
                f"{label} {index}",
                _doctor_tg_launcher_kind(candidate_path, candidate_version),
                candidate_path,
            ))
    path_tg_launcher_warning = _doctor_path_tg_launcher_warning(
        current_kind=path_tg_first_launcher_kind,
        current_path=path_tg_first_path,
        fresh_kind=fresh_shell_path_tg_first_launcher_kind,
        fresh_path=fresh_shell_path_tg_first_path,
    )
    if path_tg_launcher_warning is None:
        broken_managed = next(
            (
                p
                for k, p in (
                    (path_tg_first_launcher_kind, path_tg_first_path),
                    (fresh_shell_path_tg_first_launcher_kind, fresh_shell_path_tg_first_path),
                    (
                        python_subprocess_path_tg_first_launcher_kind,
                        python_subprocess_path_tg_first_path,
                    ),
                )
                if k == "managed-native-broken" and p
            ),
            None,
        )
        if broken_managed:
            path_tg_launcher_warning = (
                f"managed native launcher at {broken_managed} failed `--version` verification. "
                f"Run '{broken_managed} --version' to inspect stderr (such as selector ACL errors) "
                "and reset ACLs or reinstall the managed launcher."
            )
    gpu_status = _doctor_gpu_status(fast=fast)
    if fast and native_frontdoor_flavor == "cpu":
        gpu_status["search_runtime_probe"] = {
            "status": "skipped_fast_cpu_flavor",
            "requested_gpu_device_ids": [0],
            "command": None,
            "exit_code": None,
            "routing_backend": None,
            "routing_reason": None,
            "sidecar_used": None,
            "routing_gpu_device_ids": [],
            "native_error_kind": None,
            "error": None,
        }
    else:
        probed_bin = (
            Path(_strip_windows_extended_prefix(str(native_tg_binary)))
            if native_tg_binary is not None
            else None
        )
        gpu_status["search_runtime_probe"] = (
            _self._doctor_gpu_search_runtime_probe(probed_bin)
            if main_loaded
            else _doctor_gpu_search_runtime_probe(probed_bin)
        )
    # audit M10: gpu.available reflects whether a CUDA device is *present*, not whether the
    # GPU search runtime actually routes through NativeGpuBackend. Surface an honest
    # search_ready boolean derived from the runtime probe so callers don't read
    # gpu.available=true as "GPU search works".
    gpu_status["search_ready"] = (
        cast(dict[str, Any], gpu_status["search_runtime_probe"]).get("status") == "supported"
    )
    if gpu_status.get("available") and not gpu_status["search_ready"]:
        # Round-5 UX: `available=True search_ready=False` reads as "GPU is broken". It is not —
        # GPU search is experimental/opt-in. State that so agents/users don't chase a non-bug.
        gpu_status["search_ready_note"] = (
            "GPU search is experimental/opt-in; search_ready=False is expected and not a "
            "failure -- text and AST search are unaffected"
        )
    # Complete the promotion_proof tier now that the runtime probe result is available.
    # Promotion requires both NativeGpuBackend probe support AND verified 1 GB / 5 GB
    # dyno-ratchet parity + speedup evidence (never inferred from sentinel probe alone).
    promotion_proof, promotion_reason = _evaluate_doctor_dyno_promotion_status(
        bool(gpu_status["search_ready"])
    )
    gpu_status["promotion_proof"] = promotion_proof
    gpu_status["promotion_reason"] = promotion_reason
    cast(dict[str, Any], gpu_status["tier"])["promotion_proof"] = promotion_proof
    payload: dict[str, Any] = {
        "schema_version": doctor_schema_version,
        "doctor_schema_version": doctor_schema_version,
        "version": installed_version,
        "platform": sys.platform,
        "python_executable": sys.executable,
        "python_version": ".".join([str(x) for x in sys.version_info[:3]]),
        "invoked_as": sys.argv[0] if sys.argv else "tg",
        "root": str(root),
        "config": str(resolved_config),
        "native_tg_binary": (
            _strip_windows_extended_prefix(str(native_tg_binary))
            if native_tg_binary is not None
            else None
        ),
        "native_tg_binary_exists": native_tg_binary is not None,
        **({"native_tg_binary_error": native_tg_binary_error} if native_tg_binary_error else {}),
        "native_tg_binary_kind": native_tg_binary_kind,
        "native_frontdoor_flavor": native_frontdoor_flavor,
        "native_frontdoor_requested_flavor": native_frontdoor_requested_flavor,
        "native_frontdoor_asset_name": native_frontdoor_inspection.get(
            "native_frontdoor_asset_name"
        ),
        "native_frontdoor_metadata_status": native_frontdoor_inspection.get(
            "native_frontdoor_metadata_status"
        ),
        "native_frontdoor_flavor_mismatch_note": _doctor_native_frontdoor_flavor_mismatch_note(
            installed_flavor=native_frontdoor_flavor,
            requested_flavor=native_frontdoor_requested_flavor,
        ),
        "rust_core_extension_available": rust_core_extension_available,
        "search_acceleration_backend": (
            "standalone-native-tg"
            if native_tg_binary is not None
            else "rust-core-extension"
            if rust_core_extension_available
            else "python"
        ),
        "rust_binary_version": rust_binary_version,
        "rust_binary_expected_version": installed_version,
        "rust_binary_version_matches": rust_binary_version_matches,
        "rust_binary_version_status": rust_binary_version_status,
        "rust_binary_version_warning": _doctor_rust_binary_warning(
            expected_version=installed_version,
            rust_binary_version=rust_binary_version,
            rust_binary_version_status=rust_binary_version_status,
            skipped_native_tg_binaries=skipped_native_tg_binaries,
        ),
        "rust_binary_remediation": _doctor_rust_binary_remediation(
            rust_binary_version_status=rust_binary_version_status,
            native_tg_binary_kind=native_tg_binary_kind,
            python_package_version_status=python_package_version_status,
            rust_binary_version=rust_binary_version,
            source_version=source_version,
        ),
        "python_package_version_status": python_package_version_status,
        "checkout_environment": checkout_environment,
        "source_version": source_version,
        "skipped_native_tg_binaries": skipped_native_tg_binaries,
        "path_tg_candidates": path_tg_candidates,
        "path_tg_first_version": path_tg_first_version,
        "path_tg_first_launcher_kind": path_tg_first_launcher_kind,
        "path_tg_first_version_matches": _doctor_rust_binary_version_matches(
            installed_version,
            path_tg_first_version,
        ),
        "path_tg_first_is_foreign": path_tg_first_launcher_kind == "foreign",
        "path_tg_foreign_warning": path_tg_foreign_warning,
        "path_tg_foreign_remediation": _doctor_tg_foreign_remediation(
            foreign_path=path_tg_first_path if path_tg_foreign_warning else None,
            candidates=path_tg_candidates,
        ),
        "fresh_shell_path_tg_candidates": fresh_shell_path_tg_candidates,
        "fresh_shell_path_tg_first_version": fresh_shell_path_tg_first_version,
        "fresh_shell_path_tg_first_launcher_kind": fresh_shell_path_tg_first_launcher_kind,
        "fresh_shell_path_tg_first_version_matches": _doctor_rust_binary_version_matches(
            installed_version,
            fresh_shell_path_tg_first_version,
        ),
        "fresh_shell_path_tg_first_is_foreign": (
            fresh_shell_path_tg_first_launcher_kind == "foreign"
        ),
        "fresh_shell_path_tg_foreign_warning": fresh_shell_path_tg_foreign_warning,
        "fresh_shell_path_tg_foreign_remediation": _doctor_tg_foreign_remediation(
            foreign_path=(
                fresh_shell_path_tg_first_path if fresh_shell_path_tg_foreign_warning else None
            ),
            candidates=fresh_shell_path_tg_candidates,
        ),
        "python_subprocess_path_tg_first": python_subprocess_path_tg_first,
        "python_subprocess_path_tg_first_version": python_subprocess_path_tg_first_version,
        "python_subprocess_path_tg_first_launcher_kind": (
            python_subprocess_path_tg_first_launcher_kind
        ),
        "python_subprocess_path_tg_first_version_matches": (
            _doctor_rust_binary_version_matches(
                installed_version,
                python_subprocess_path_tg_first_version,
            )
        ),
        "python_subprocess_path_tg_first_is_foreign": (
            python_subprocess_path_tg_first_launcher_kind == "foreign"
        ),
        "python_subprocess_path_tg_foreign_warning": (python_subprocess_path_tg_foreign_warning),
        "python_subprocess_path_tg_foreign_remediation": _doctor_tg_foreign_remediation(
            foreign_path=(
                python_subprocess_path_tg_first_path
                if python_subprocess_path_tg_foreign_warning
                else None
            ),
            candidates=python_subprocess_remediation_candidates,
        ),
        "path_tg_launcher_warning": path_tg_launcher_warning,
        "mcp_stdio_launcher_warning": _doctor_mcp_stdio_launcher_warning(
            native_tg_binary=native_tg_binary,
            launchers=mcp_stdio_launchers,
            path_tg_candidates=path_tg_candidates,
        ),
        "shell_escaping_guidance": _doctor_shell_escaping_guidance(),
        "gpu": gpu_status,
        "ast_grep": _self._doctor_ast_grep_status() if main_loaded else _doctor_ast_grep_status(),
        "ast_cache": _doctor_ast_cache_status(str(root), str(resolved_config)),
        "resident_worker": _doctor_resident_worker_status(str(root)),
        "env": {
            key: (
                _strip_windows_extended_prefix(os.environ[key])
                if key == "TG_NATIVE_TG_BINARY"
                else os.environ[key]
            )
            for key in env_keys
            if os.environ.get(key)
        },
        "session_daemon": (
            _self._doctor_session_daemon_status(str(root))
            if main_loaded
            else _doctor_session_daemon_status(str(root))
        ),
        "dense_model": _doctor_dense_model_status(),
        "dense_routing": _doctor_dense_routing_status(),
        "native_embeddings_ready": _native_embeddings_ready(),
    }

    # A90 PATH-honesty (docs/plans/2026-08-11-doctor-path-honesty.md): surface the resolved
    # `tg`-vs-expected-wheel mismatch and the wheel-vs-PyPI drift as an aggregate health signal
    # so a foreign 0.32.0 shadow or a stale install is UNMISSABLE, not just scattered booleans.
    if fast:
        pypi_latest = None
    elif main_loaded:
        pypi_latest = _self._latest_pypi_tensor_grep_version()
    else:
        from tensor_grep.cli.native_frontdoor import _latest_pypi_tensor_grep_version

        pypi_latest = _latest_pypi_tensor_grep_version()
    payload["pypi_latest"] = pypi_latest
    installed_behind_pypi = _doctor_installed_behind_pypi(installed_version, pypi_latest)
    payload["installed_behind_pypi"] = installed_behind_pypi
    route_entries = [
        {
            "route": "path",
            "path": path_tg_first_path,
            "version": path_tg_first_version,
            "kind": path_tg_first_launcher_kind,
            "foreign": path_tg_first_launcher_kind == "foreign",
            "version_matches": _doctor_route_version_matches(
                installed_version, path_tg_first_version
            ),
        },
        {
            "route": "fresh_shell_path",
            "path": fresh_shell_path_tg_first_path,
            "version": fresh_shell_path_tg_first_version,
            "kind": fresh_shell_path_tg_first_launcher_kind,
            "foreign": fresh_shell_path_tg_first_launcher_kind == "foreign",
            "version_matches": _doctor_route_version_matches(
                installed_version, fresh_shell_path_tg_first_version
            ),
        },
        {
            "route": "python_subprocess_path",
            "path": python_subprocess_path_tg_first_path,
            "version": python_subprocess_path_tg_first_version,
            "kind": python_subprocess_path_tg_first_launcher_kind,
            "foreign": python_subprocess_path_tg_first_launcher_kind == "foreign",
            "version_matches": _doctor_route_version_matches(
                installed_version, python_subprocess_path_tg_first_version
            ),
        },
    ]
    shadow_launchers = _doctor_shadow_launchers(route_entries)
    payload["shadow_launchers"] = shadow_launchers
    stale_managed_bridges = _doctor_stale_managed_bridges(
        [*path_tg_candidates, *fresh_shell_path_tg_candidates],
        installed_version=installed_version,
        native_tg_binary=native_tg_binary,
    )
    payload["stale_managed_bridges"] = stale_managed_bridges
    payload["stale_managed_bridges_warning"] = _doctor_stale_managed_bridges_warning(
        stale_managed_bridges,
        installed_version=installed_version,
    )
    payload["failed_activation_warning"] = failed_activation_warning(installed_version)
    payload["installation_health"] = _doctor_installation_health(
        shadow_launchers,
        installed_version=installed_version,
        installed_behind_pypi=installed_behind_pypi,
        pypi_unavailable=pypi_latest is None,
        pypi_latest=pypi_latest,
    )
    if with_lsp and not fast:
        lsp_statuses = (
            _self._doctor_lsp_provider_statuses(str(root))
            if main_loaded
            else _doctor_lsp_provider_statuses(str(root))
        )
        lsp_providers = _normalize_lsp_provider_entries(
            _doctor_apply_lsp_missing_component_remediation(
                _doctor_apply_lsp_workspace_warnings(lsp_statuses)
            )
        )
        lsp_providers_by_language = _doctor_lsp_providers_by_language(lsp_providers)
        lsp_pool_proof = _evaluate_lsp_warm_pool_proof(lsp_providers)
        payload["lsp"] = {
            "schema_version": doctor_lsp_schema_version,
            "enabled": True,
            "probe_timeout_seconds": _doctor_lsp_probe_timeout_seconds(),
            "lsp_proof": lsp_pool_proof["lsp_proof"],
            "not_lsp_proof_reason": lsp_pool_proof["not_lsp_proof_reason"],
            "lsp_proof_summary": lsp_pool_proof,
            "providers": lsp_providers,
            "providers_by_language": lsp_providers_by_language,
        }
    else:
        lsp_providers = []
        lsp_providers_by_language = {}
        payload["lsp"] = {
            "schema_version": doctor_lsp_schema_version,
            "enabled": False,
            "probe_timeout_seconds": None,
            "lsp_proof": False,
            "not_lsp_proof_reason": "LSP warm pool verification was not run.",
            "providers": lsp_providers,
            "providers_by_language": lsp_providers_by_language,
        }
    payload["lsp_provider_items"] = lsp_providers
    payload["lsp_providers"] = lsp_providers_by_language
    return payload


def _interpreter_belongs_to_checkout(
    python_executable: Any,
    checkout_root: Any,
    checkout_environment: Any,
) -> bool:
    if not isinstance(checkout_environment, dict):
        return False
    if checkout_environment.get("status") not in {"current", "stale_editable"}:
        return False
    if not isinstance(python_executable, str) or not python_executable:
        return False
    root_str = checkout_environment.get("root") or checkout_root
    if not isinstance(root_str, str) or not root_str:
        return False
    try:
        venv_root = (Path(root_str) / ".venv").resolve()
        # Resolve only the parent directory so POSIX venv symlinks (.venv/bin/python -> /usr/bin/python3)
        # are not dereferenced out of the checkout's .venv tree.
        exe_parent = Path(os.path.abspath(python_executable)).parent.resolve()
        return exe_parent.is_relative_to(venv_root)
    except OSError:
        return False


def _format_reinstall_hint_command(python_executable: Any, checkout_root: Any) -> str:
    def _quote_arg(value: str) -> str:
        return f'"{value}"' if any(ch.isspace() for ch in value) else value

    parts = ["uv", "pip", "install"]
    if isinstance(python_executable, str) and python_executable:
        parts.extend(["--python", _quote_arg(python_executable)])
    target = _quote_arg(checkout_root) if isinstance(checkout_root, str) and checkout_root else "."
    parts.extend(["--no-deps", "--reinstall", target])
    return " ".join(parts)


_MAX_LSP_LAST_ERROR_LEN = 240
_MAX_LSP_LAST_ERROR_PARSE_LEN = 4096
_MAX_LSP_LAST_ERROR_NESTING = 16


def _within_lsp_error_nesting_limit(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch in "{[(":
            depth += 1
            if depth > _MAX_LSP_LAST_ERROR_NESTING:
                return False
        elif ch in "}])":
            depth = max(0, depth - 1)
    return True


def _normalize_lsp_last_error(raw: Any) -> str | None:
    if raw is None:
        return None
    parsed: Any = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        bounded = stripped[:_MAX_LSP_LAST_ERROR_PARSE_LEN]
        if (
            len(stripped) <= _MAX_LSP_LAST_ERROR_PARSE_LEN
            and stripped.startswith("{")
            and stripped.endswith("}")
            and _within_lsp_error_nesting_limit(stripped)
        ):
            try:
                parsed = ast.literal_eval(stripped)
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                try:
                    parsed = json.loads(stripped)
                except (ValueError, RecursionError, MemoryError):
                    parsed = bounded
        else:
            parsed = bounded
    if isinstance(parsed, dict):
        code = parsed.get("code")
        raw_message = parsed.get("message") or parsed.get("error")
        if raw_message is not None and str(raw_message).strip():
            msg_text = str(raw_message)[:_MAX_LSP_LAST_ERROR_PARSE_LEN]
            msg_lines = [line.strip() for line in msg_text.splitlines() if line.strip()]
            first = " ".join(msg_lines[0].split()) if msg_lines else ""
            if code is not None and str(code) not in first:
                summary = f"LSP error {code}: {first}" if first else f"LSP error {code}"
            else:
                summary = first
        elif code is not None:
            summary = f"LSP error {code}"
        else:
            summary = " ".join(str(parsed)[:_MAX_LSP_LAST_ERROR_PARSE_LEN].split())
    else:
        text = str(parsed)[:_MAX_LSP_LAST_ERROR_PARSE_LEN]
        non_empty = [line.strip() for line in text.splitlines() if line.strip()]
        summary = " ".join(non_empty[0].split()) if non_empty else ""
    if not summary:
        return None
    if len(summary) > _MAX_LSP_LAST_ERROR_LEN:
        return summary[: _MAX_LSP_LAST_ERROR_LEN - 3].rstrip() + "..."
    return summary


def _normalize_lsp_provider_entries(
    providers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for provider in providers:
        entry = dict(provider)
        if not entry.get("health") and "health_status" in entry:
            entry["health"] = entry["health_status"]
        if "last_error" in entry:
            entry["last_error"] = _normalize_lsp_last_error(entry["last_error"])
        normalized.append(entry)
    return normalized


def _summarize_doctor_last_error(last_error: Any) -> str:
    text = str(last_error)
    non_empty_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not non_empty_lines:
        return text.strip()
    first = non_empty_lines[0]
    if len(non_empty_lines) > 1:
        return f"{first} (...; run with --json for full error)"
    return first


def _render_doctor_payload(payload: dict[str, Any]) -> str:
    lines = [
        "tensor-grep doctor",
        f"version: {payload['version']}",
        f"platform: {payload['platform']}",
        f"python: {payload['python_executable']} ({payload.get('python_version', 'unknown')})",
        f"invoked_as: {payload['invoked_as']}",
        f"root: {payload['root']}",
    ]
    # A90 PATH-honesty: scream loudly when the aggregate installation health is not ok, so a
    # foreign 0.32.0 shadow or a stale install can never be missed in human output. This line is
    # human-only (never touches the --json envelope).
    health = payload.get("installation_health")
    if health and health != "ok":
        lines.append(f"warning: installation_health={health}")
        if health == "foreign_launcher" or health == "launcher_version_mismatch":
            lines.append(
                "  one or more resolved `tg` launchers are foreign or not the installed wheel "
                "version (see shadow_launchers); pin the wheel: uvx --from "
                f"tensor-grep=={payload['version']} tg ..."
            )
        elif health == "managed_launcher_broken":
            lines.append(
                "  the managed native `tg` launcher failed `--version` verification; "
                "run `python -m tensor_grep repair-launcher` or check `~/.tensor-grep/bin/tg.exe --version` stderr"
            )
        elif health == "stale_install":
            lines.append(
                "  the installed wheel is behind the latest PyPI release "
                f"(pypi_latest={payload.get('pypi_latest')}); run `tg upgrade`"
            )
        elif health == "unknown_pypi":
            lines.append(
                "  could not reach PyPI to verify freshness (offline?); install state is "
                "unverified, not clean"
            )
        elif health == "unverifiable_version":
            lines.append(
                "  one or more versions could not be parsed; install state is unverifiable, "
                "not clean"
            )
    stale_managed_bridges = cast(
        list[dict[str, str | None]],
        payload.get("stale_managed_bridges", []),
    )
    stale_bridges_warning = payload.get("stale_managed_bridges_warning")
    if not stale_bridges_warning and stale_managed_bridges:
        stale_bridges_warning = _doctor_stale_managed_bridges_warning(
            stale_managed_bridges,
            installed_version=str(payload.get("version") or "unknown"),
        )
    if stale_bridges_warning:
        lines.append(f"warning: {stale_bridges_warning}")
    if activation_warning := payload.get("failed_activation_warning"):
        lines.append(f"warning: {activation_warning}")
    native_tg_binary = payload.get("native_tg_binary")
    lines.append(f"native_tg_binary: {native_tg_binary or 'missing'}")
    if error := payload.get("native_tg_binary_error"):
        lines.append(f"native_tg_binary_error: {error}")
    lines.append(f"native_tg_binary_kind: {payload.get('native_tg_binary_kind', 'unknown')}")
    if native_frontdoor_flavor := payload.get("native_frontdoor_flavor"):
        lines.append(
            "native_frontdoor_flavor: "
            f"{native_frontdoor_flavor} "
            f"requested={payload.get('native_frontdoor_requested_flavor') or 'unknown'}"
        )
    if flavor_mismatch_note := payload.get("native_frontdoor_flavor_mismatch_note"):
        lines.append(f"native_frontdoor_flavor_mismatch_note: {flavor_mismatch_note}")
    lines.append(
        f"search_acceleration_backend: {payload.get('search_acceleration_backend', 'unknown')}"
    )
    if rust_version := payload.get("rust_binary_version"):
        lines.append(f"rust_binary_version:\n  {rust_version.replace(chr(10), chr(10) + '  ')}")
    if rust_binary_warning := payload.get("rust_binary_version_warning"):
        lines.append(f"rust_binary_version_warning: {rust_binary_warning}")
    if rust_binary_remediation := payload.get("rust_binary_remediation"):
        lines.append(f"rust_binary_remediation: {rust_binary_remediation}")
    if (status := payload.get("python_package_version_status")) and status != "ok":
        lines.append(f"python_package_version_status: {status}")
        checkout_env = payload.get("checkout_environment")
        python_exe = payload.get("python_executable")
        checkout_root = (
            checkout_env.get("root")
            if isinstance(checkout_env, dict) and checkout_env.get("root")
            else payload.get("root")
        )
        if status in {"stale_editable", "version_mismatch"} and _interpreter_belongs_to_checkout(
            python_exe, checkout_root, checkout_env
        ):
            reinstall_cmd = _format_reinstall_hint_command(python_exe, checkout_root)
            if status == "stale_editable":
                lines.append(
                    "  hint: editable package metadata is behind pyproject.toml; "
                    f"run `{reinstall_cmd}`"
                )
            else:
                lines.append(
                    "  hint: installed package version differs from checkout pyproject.toml; "
                    f"run `{reinstall_cmd}`"
                )
    checkout_environment = payload.get("checkout_environment")
    if isinstance(checkout_environment, dict):
        lines.append(f"checkout_environment: {checkout_environment.get('status')}")
        if remediation := checkout_environment.get("remediation"):
            lines.append(f"checkout_environment_remediation: {remediation}")
    skipped_native_tg_binaries = cast(
        list[dict[str, str | None]],
        payload.get("skipped_native_tg_binaries", []),
    )
    if skipped_native_tg_binaries:
        lines.append("skipped_native_tg_binaries:")
        for candidate in skipped_native_tg_binaries:
            lines.append(
                "  "
                f"{candidate.get('path')} "
                f"kind={candidate.get('kind') or 'unknown'} "
                f"version={candidate.get('version') or 'unknown'} "
                f"status={candidate.get('version_status') or 'unknown'}"
            )
    path_tg_candidates = cast(list[dict[str, str | None]], payload.get("path_tg_candidates", []))
    if path_tg_candidates:
        lines.append("path_tg_candidates:")
        for candidate in path_tg_candidates:
            lines.append(
                f"  {candidate.get('path')} version={candidate.get('version') or 'unknown'}"
            )
        lines.append(
            "path_tg_first_launcher_kind: "
            f"{payload.get('path_tg_first_launcher_kind') or 'unknown'}"
        )
        if payload.get("path_tg_first_version_matches") is False:
            lines.append(
                f"path_tg_warning: first PATH tg reports {payload.get('path_tg_first_version')} "
                f"expected {payload.get('version')}"
            )
    stale_managed_bridges = cast(
        list[dict[str, str | None]],
        payload.get("stale_managed_bridges", []),
    )
    if stale_managed_bridges:
        lines.append("stale_managed_bridges:")
        for bridge in stale_managed_bridges:
            lines.append(
                f"  {bridge.get('path')} version={bridge.get('version') or 'unknown'} "
                f"expected={bridge.get('expected_version') or payload.get('version')}"
            )
    fresh_shell_path_tg_candidates = cast(
        list[dict[str, str | None]],
        payload.get("fresh_shell_path_tg_candidates", []),
    )
    if fresh_shell_path_tg_candidates:
        first_fresh = fresh_shell_path_tg_candidates[0]
        lines.append(
            "fresh_shell_path_tg_first: "
            f"{first_fresh.get('path')} "
            f"kind={payload.get('fresh_shell_path_tg_first_launcher_kind') or 'unknown'} "
            f"version={first_fresh.get('version') or 'unknown'}"
        )
    python_subprocess_path_tg_first = cast(
        dict[str, str | None] | None,
        payload.get("python_subprocess_path_tg_first"),
    )
    if python_subprocess_path_tg_first:
        lines.append(
            "python_subprocess_path_tg_first: "
            f"{python_subprocess_path_tg_first.get('path')} "
            f"kind={payload.get('python_subprocess_path_tg_first_launcher_kind') or 'unknown'} "
            f"version={python_subprocess_path_tg_first.get('version') or 'unknown'}"
        )
    if launcher_warning := payload.get("path_tg_launcher_warning"):
        lines.append(f"path_tg_launcher_warning: {launcher_warning}")
    if mcp_stdio_launcher_warning := payload.get("mcp_stdio_launcher_warning"):
        lines.append(f"mcp_stdio_launcher_warning: {mcp_stdio_launcher_warning}")
    if python_subprocess_warning := payload.get("python_subprocess_path_tg_foreign_warning"):
        lines.append(f"python_subprocess_path_tg_foreign_warning: {python_subprocess_warning}")
    if python_subprocess_remediation := payload.get(
        "python_subprocess_path_tg_foreign_remediation"
    ):
        lines.append(
            f"python_subprocess_path_tg_foreign_remediation: {python_subprocess_remediation}"
        )
    shell_escaping_guidance = cast(dict[str, Any], payload.get("shell_escaping_guidance", {}))
    if shell_escaping_guidance:
        powershell_guidance = cast(
            dict[str, Any],
            shell_escaping_guidance.get("powershell", {}),
        )
        cmd_guidance = cast(dict[str, Any], shell_escaping_guidance.get("cmd", {}))
        lines.append("shell_escaping_guidance:")
        lines.append(
            "  PowerShell: "
            f"{powershell_guidance.get('summary')} "
            f"{powershell_guidance.get('recommendation')} "
            f"example={powershell_guidance.get('literal_pattern_example')}"
        )
        metacharacters = ", ".join(str(item) for item in cmd_guidance.get("metacharacters", []))
        lines.append(
            "  cmd.exe metacharacters: "
            f"{metacharacters}. "
            f"{cmd_guidance.get('recommendation')} "
            f"example={cmd_guidance.get('literal_pattern_example')}"
        )

    gpu_payload = cast(dict[str, Any], payload.get("gpu", {}))
    gpu_tier = cast(dict[str, Any], gpu_payload.get("tier", {}))
    lines.append(
        f"gpu: available={gpu_payload.get('available', False)} "
        f"search_ready={gpu_payload.get('search_ready', False)}"
    )
    if gpu_payload.get("available") and not gpu_payload.get("search_ready"):
        lines.append(
            "  note: search_ready=False is expected -- GPU search is experimental/opt-in, "
            "not a failure; text and AST search are unaffected"
        )
    if gpu_tier:
        lines.append(
            f"  tier: installed={gpu_tier.get('installed', False)} "
            f"usable={gpu_tier.get('usable', False)} "
            f"promotion_proof={gpu_tier.get('promotion_proof', False)}"
        )
    if gpu_payload.get("error"):
        lines.append(f"  error: {gpu_payload['error']}")
    for dev in gpu_payload.get("devices", []):
        lines.append(f"  device {dev.get('id')}: {dev.get('vram_total_mb')} MB VRAM")

    ast_payload = cast(dict[str, Any], payload.get("ast_cache", {}))
    lines.append(f"ast_cache: exists={ast_payload.get('exists', False)}")
    if ast_payload.get("exists"):
        lines.append(f"  size: {ast_payload.get('size_bytes')} bytes")
        lines.append(f"  mtime: {ast_payload.get('mtime')}")
        lines.append(f"  stale: {ast_payload.get('stale')}")
    else:
        lines.append(
            "  hint: cache cold -- run `tg map .` once to warm it "
            "(avoids ~20-30s first-query latency on large trees)"
        )

    ast_grep_payload = cast(dict[str, Any], payload.get("ast_grep", {}))
    ast_grep_options = "/".join(
        str(option) for option in ast_grep_payload.get("semantic_run_options", [])
    )
    lines.append(
        "ast_grep: "
        f"available={ast_grep_payload.get('available', False)} "
        f"binary={ast_grep_payload.get('binary') or 'missing'} "
        f"semantic_run_options={ast_grep_options or 'unknown'} "
        f"timeout_seconds={ast_grep_payload.get('timeout_seconds') or 'unknown'}"
    )
    if ast_grep_payload.get("install_hint"):
        lines.append(f"  install_hint: {ast_grep_payload['install_hint']}")
    if ast_grep_payload.get("error"):
        lines.append(f"  error: {ast_grep_payload['error']}")

    worker_payload = cast(dict[str, Any], payload.get("resident_worker", {}))
    lines.append(
        f"resident_worker: port_file_exists={worker_payload.get('port_file_exists', False)} "
        f"port={worker_payload.get('port')} responding={worker_payload.get('responding', False)}"
    )

    env_payload = cast(dict[str, str], payload.get("env", {}))
    if env_payload:
        lines.append("env:")
        for key in sorted(env_payload):
            lines.append(f"  {key}={env_payload[key]}")

    session_payload = cast(dict[str, Any], payload["session_daemon"])
    if session_payload.get("running"):
        lines.append(
            "session_daemon: "
            f"running host={session_payload['host']} port={session_payload['port']} pid={session_payload['pid']}"
        )
    else:
        state = "stale-metadata" if session_payload.get("stale_metadata") else "stopped"
        state = "unknown" if session_payload.get("root_error") else state
        lines.append(f"session_daemon: {state}")
        if state == "stale-metadata":
            from tensor_grep.cli.doctor_launcher_probe import format_stale_daemon_cleanup_hint

            cleanup_hint = session_payload.get("cleanup_hint") or format_stale_daemon_cleanup_hint(
                str(session_payload.get("root") or ".")
            )
            lines.append(f"  cleanup_hint: {cleanup_hint}")

    # tg-ledger step-0 (demand instrumentation, see docs/multi_agent_context_plane.md): a single
    # human summary line for the trailing-14-day demand receipt that the daemon persists to
    # daemon_metrics.json (read-back works even when the daemon is currently stopped).
    demand_metrics = cast(dict[str, Any], session_payload.get("demand_metrics") or {})
    demand_days_covered = int(demand_metrics.get("days_covered", 0) or 0)
    if "error" in demand_metrics or demand_days_covered == 0:
        demand_pre_gate = "NO-COVERAGE"
    else:
        demand_pre_gate = "MET" if demand_metrics.get("pre_gate_met") else "NOT-MET"
    lines.append(
        "session_daemon_demand(14d): "
        f"clients={int(demand_metrics.get('max_distinct_client_pids_14d', 0) or 0)} "
        f"concurrent_days={int(demand_metrics.get('days_with_2plus_concurrent', 0) or 0)} "
        f"dup_requests={int(demand_metrics.get('dup_requests_14d', 0) or 0)} "
        f"pre_gate={demand_pre_gate}"
    )

    lsp_payload = cast(dict[str, Any], payload.get("lsp", {}))
    lines.append(f"native_embeddings_ready: {payload.get('native_embeddings_ready', False)}")
    if lsp_payload.get("enabled"):
        lines.append(f"lsp_proof: {lsp_payload.get('lsp_proof', False)}")
        lines.append("lsp_providers:")
        if lsp_payload.get("probe_timeout_seconds") is not None:
            lines.append(f"lsp_probe_timeout_seconds: {lsp_payload['probe_timeout_seconds']}")
        for current in cast(list[dict[str, Any]], lsp_payload.get("providers", [])):
            command = current.get("command") or []
            command_str = " ".join(str(part) for part in command) if command else "missing"
            status = "running" if current.get("running") else "idle"
            availability = "available" if current.get("available") else "unavailable"
            source = current.get("command_source", "path")
            managed_root = current.get("managed_provider_root")
            last_error = current.get("last_error")
            health_status = current.get("health_status", "unknown")
            health_check = current.get("health_check", "unknown")
            lsp_proof = current.get("lsp_proof", False)
            not_lsp_proof_reason = current.get("not_lsp_proof_reason")
            suffix = f" last_error={_summarize_doctor_last_error(last_error)}" if last_error else ""
            if managed_root:
                suffix = f" managed_root={managed_root}{suffix}"
            if not_lsp_proof_reason:
                suffix = f"{suffix} not_lsp_proof_reason={not_lsp_proof_reason}"
            lines.append(
                f"  {current['language']}: {availability}/{status} "
                f"health={health_status} health_check={health_check} "
                f"lsp_proof={lsp_proof} source={source} command={command_str}{suffix}"
            )
    else:
        lines.append("lsp_providers: disabled")
    return "\n".join(lines)


def _try_fast_doctor_cli(doctor_args: list[str]) -> bool:
    path_arg: str | None = None
    config_arg: str | None = "sgconfig.yml"
    json_output = False
    fast_seen = False
    index = 0
    while index < len(doctor_args):
        token = doctor_args[index]
        if token in {"--help", "-h", "--help-all"}:
            return False
        if token == "--fast":
            fast_seen = True
            index += 1
        elif token in {"--with-lsp", "--no-lsp"}:
            index += 1
        elif token == "--json":
            json_output = True
            index += 1
        elif token in {"--config", "-c"}:
            if index + 1 >= len(doctor_args):
                return False
            config_arg = doctor_args[index + 1]
            index += 2
        elif token.startswith("--config="):
            config_arg = token.split("=", 1)[1]
            index += 1
        elif token.startswith("-c="):
            config_arg = token.split("=", 1)[1]
            index += 1
        elif token == "--":
            if index + 2 != len(doctor_args) or path_arg is not None:
                return False
            path_arg = doctor_args[index + 1]
            break
        elif token.startswith("-") or path_arg is not None:
            return False
        else:
            path_arg = token
            index += 1
    if not fast_seen:
        return False

    import json

    payload = _build_doctor_payload(
        path_arg or ".",
        config=config_arg,
        with_lsp=False,
        fast=True,
    )
    print(json.dumps(payload, indent=2) if json_output else _render_doctor_payload(payload))
    return True
