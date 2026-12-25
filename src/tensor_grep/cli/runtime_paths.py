# perf (+10% campaign #6 / F2.5): `json` and `shutil` moved to function-local imports at their
# only call sites below (`_read_native_frontdoor_metadata`, `translate_path_for_windows_binary`,
# `resolve_ripgrep_binary`) -- this whole module is imported EAGERLY at `cli/bootstrap.py`'s
# module level (`from tensor_grep.cli.runtime_paths import (env_flag_enabled,
# resolve_native_tg_binary, resolve_ripgrep_binary)`), so its own top-level imports are paid on
# EVERY `tg` invocation, including the trivial `--version`/`-V` fast path -- which calls neither
# `resolve_ripgrep_binary` nor `_read_native_frontdoor_metadata`/`translate_path_for_windows_binary`
# (see `bootstrap._print_version`, which never touches this module beyond names already imported).
# See `tests/unit/test_bootstrap_fast_path_imports.py` for the regression test that pins this.
from __future__ import annotations

import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from tensor_grep.io.executable_paths import is_batch_file
from tensor_grep.io.executable_paths import resolve_executable_path as resolve_executable_path

NATIVE_FRONTDOOR_METADATA_FILENAME = "tg-native-metadata.json"


def env_flag_enabled(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def env_flag_disabled(name: str) -> bool:
    """Mirror of ``env_flag_enabled`` for a default-ON, opt-out env flag.

    ``env_flag_enabled`` cannot express "on unless explicitly turned off" -- it treats unset as
    falsy. This answers the opt-out question directly: true only when the variable is explicitly
    set to a recognized falsy token (``0``/``false``/``no``/``off``, case-insensitive, trimmed).
    An unset variable -- or any other value -- is NOT "disabled"; the caller applies its own
    default-on behavior via ``not env_flag_disabled(...)``.
    """
    value = os.environ.get(name, "").strip().lower()
    return value in {"0", "false", "no", "off"}


def _current_python_bin_dirs() -> set[Path]:
    executable = Path(sys.executable)
    bin_dirs = {executable.parent}
    try:
        bin_dirs.add(executable.resolve().parent)
    except OSError:
        pass
    return bin_dirs


def _looks_like_python_scripts_launcher(candidate: Path) -> bool:
    """Reject console-entrypoint shims from Python installation script dirs.

    The current environment check handles local venv shims. The Windows
    installation layout additionally exposes console launchers under
    ``...\\PythonXY\\Scripts\\``; those also recurse back into the Python CLI and
    are never native `tg` binaries.
    """
    candidate_bin_dirs = {candidate.parent}
    try:
        candidate_bin_dirs.add(candidate.resolve().parent)
    except OSError:
        pass
    if not _current_python_bin_dirs().isdisjoint(candidate_bin_dirs):
        return True

    if sys.platform.startswith("win") and candidate.parent.name.lower() == "scripts":
        scripts_dir = candidate.parent
        python_root = scripts_dir.parent
        return (
            (scripts_dir / "python.exe").is_file()
            or (scripts_dir / "pythonw.exe").is_file()
            or (python_root / "python.exe").is_file()
            or (python_root / "pythonw.exe").is_file()
            or (python_root / "pyvenv.cfg").is_file()
        )

    return False


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _read_project_version_fallback() -> str:
    try:
        pyproject_path = _repo_root() / "pyproject.toml"
        for line in pyproject_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("version = "):
                return stripped.split('"', 2)[1]
    except Exception:
        pass
    return "0.0.0"


# Safe to cache (unlike `_native_tg_version` below, whose docstring at `inspect_native_tg_binary`
# warns against a path-keyed cache going stale across an `os.replace` swap): this function takes
# no arguments and only reads pyproject.toml + installed package metadata, neither of which change
# within a single process lifetime. Called on every daemon probe (`_probe_daemon` in
# session_daemon.py) since the daemon became default-on for symbol commands, so an uncached
# pyproject.toml read + importlib.metadata scan on every probe is wasted I/O.
@lru_cache(maxsize=1)
def _expected_tg_version() -> str:
    source_version = _read_project_version_fallback()
    try:
        from importlib.metadata import version

        installed_version = version("tensor-grep")
    except Exception:
        return source_version
    if source_version != "0.0.0" and source_version != installed_version:
        return source_version
    return installed_version


def _native_tg_version(candidate: Path) -> str | None:
    from tensor_grep.cli.frontdoor_hops import probe_env

    child_env = probe_env()
    if child_env is None:  # TG_FRONTDOOR_HOPS limit/malformed: do not spawn native tg
        return None
    try:
        from tensor_grep.cli.subprocess_policy import decode_protocol_output

        result = subprocess.run(
            [str(candidate), "--version"],
            env=child_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=False,
            timeout=2,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        stdout = decode_protocol_output(result.stdout)
    except UnicodeDecodeError:
        return None
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return None


def _native_tg_version_matches(expected_version: str, version_text: str | None) -> bool:
    if version_text is None:
        return False
    return bool(re.search(rf"\b{re.escape(expected_version)}\b", version_text))


def native_frontdoor_metadata_path(native_binary: Path) -> Path:
    return native_binary.with_name(NATIVE_FRONTDOOR_METADATA_FILENAME)


def _read_native_frontdoor_metadata(native_binary: Path) -> dict[str, str]:
    import json

    metadata_path = native_frontdoor_metadata_path(native_binary)
    try:
        # Bounded + fail-closed (gate NIT-2 on #704): this reader now also runs on the agent
        # GPU-evidence path via is_cross_domain_native_binary, so a corrupt sidecar file must
        # degrade to "invalid", never propagate. UnicodeDecodeError is a ValueError (NOT an
        # OSError, and json.JSONDecodeError is itself a ValueError subclass), so catching
        # (OSError, ValueError) covers unreadable, non-UTF8, and malformed-JSON uniformly.
        # The size cap keeps a bogus multi-GB file from stalling a diagnostic probe.
        if metadata_path.stat().st_size > 1_048_576:
            return {"native_frontdoor_metadata_status": "invalid"}
        raw = json.loads(metadata_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"native_frontdoor_metadata_status": "invalid"}
    if not isinstance(raw, dict):
        return {"native_frontdoor_metadata_status": "invalid"}
    metadata = {
        "native_frontdoor_metadata_status": "present",
    }
    field_map = {
        "asset_flavor": "native_frontdoor_flavor",
        "requested_asset_flavor": "native_frontdoor_requested_flavor",
        "asset_name": "native_frontdoor_asset_name",
        "version": "native_frontdoor_metadata_version",
    }
    for source_key, target_key in field_map.items():
        value = raw.get(source_key)
        if isinstance(value, str) and value:
            metadata[target_key] = value
    return metadata


def _in_tree_native_tg_candidates(*, repo_root: Path, binary_name: str) -> list[Path]:
    candidates = [
        repo_root / "rust_core" / "target" / "release" / binary_name,
        repo_root / "rust_core" / "target" / "debug" / binary_name,
    ]
    existing = [candidate.resolve() for candidate in candidates if candidate.is_file()]
    return sorted(existing, key=lambda candidate: candidate.stat().st_mtime_ns, reverse=True)


def iter_in_tree_native_tg_binaries() -> list[Path]:
    binary_name = "tg.exe" if sys.platform.startswith("win") else "tg"
    return _in_tree_native_tg_candidates(repo_root=_repo_root(), binary_name=binary_name)


def _native_candidate_matches_current_package(candidate: Path, *, expected_version: str) -> bool:
    return _native_tg_version_matches(expected_version, _native_tg_version(candidate))


def _path_binary_candidates(binary_name: str) -> list[Path]:
    candidates: list[Path] = []
    seen: set[Path] = set()
    for raw_entry in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_entry:
            continue
        candidate = Path(raw_entry).expanduser() / binary_name
        try:
            is_file = candidate.is_file()
        except OSError:
            continue
        if not is_file or is_batch_file(str(candidate)):
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate.absolute()
        if resolved in seen:
            continue
        seen.add(resolved)
        candidates.append(resolved)
    return candidates


def inspect_native_tg_binary(
    candidate: Path,
    *,
    repo_root: Path | None = None,
    expected_version: str | None = None,
    version_text: str | None = None,
) -> dict[str, str | None]:
    """Return non-destructive native tg version metadata for diagnostics.

    `version_text`, when provided, is trusted as-is and skips the internal `_native_tg_version`
    subprocess spawn -- GPU Phase-0 gate-nit #172 NIT-1: the doctor path already spawns its own
    `tg --version` via `_doctor_rust_binary_version` before calling this function, so spawning a
    SECOND `--version` subprocess for the identical binary here was pure duplication. Do not
    `@lru_cache` `_native_tg_version` itself to "fix" this a different way -- it is also called by
    installer verification, which re-reads the SAME path across a candidate loop after
    `os.replace`; a path-keyed cache would return a stale pre-replace version there.
    """
    root = repo_root or _repo_root()
    expected = expected_version or _expected_tg_version()
    try:
        resolved = candidate.expanduser().resolve()
    except OSError:
        resolved = candidate.expanduser().absolute()

    binary_name = "tg.exe" if sys.platform.startswith("win") else "tg"
    release_binary = (root / "rust_core" / "target" / "release" / binary_name).resolve()
    debug_binary = (root / "rust_core" / "target" / "debug" / binary_name).resolve()
    resolved_parts = {part.lower() for part in resolved.parts}
    if resolved == release_binary:
        kind = "in-tree-release"
    elif resolved == debug_binary:
        kind = "in-tree-debug"
    elif ".tensor-grep" in resolved_parts and "bin" in resolved_parts:
        kind = "managed-native"
    else:
        kind = "external"

    if version_text is None and resolved.is_file():
        version_text = _native_tg_version(resolved)
    if not resolved.is_file():
        version_status = "missing"
    elif _native_tg_version_matches(expected, version_text):
        version_status = "matches"
    elif version_text:
        version_status = "stale"
    else:
        version_status = "unknown"

    metadata = _read_native_frontdoor_metadata(resolved)
    payload = {
        "path": str(resolved),
        "kind": kind,
        "version": version_text,
        "expected_version": expected,
        "version_status": version_status,
    }
    payload.update(metadata)
    return payload


class BatchOverrideError(FileNotFoundError):
    """The native tg override names a batch file."""


def batch_override_error() -> str | None:
    """Why the native tg override cannot be used, when it names a batch file."""
    for variable in ("TG_NATIVE_TG_BINARY", "TG_MCP_TG_BINARY"):
        if value := os.environ.get(variable):
            path = Path(value).expanduser()
            if path.is_file() and is_batch_file(str(path)):
                return f"{variable} names {path}, a batch file; it must name a program (.exe)."
            break
    return None


@lru_cache(maxsize=1)
def resolve_native_tg_binary() -> Path | None:
    repo_root = _repo_root()
    binary_name = "tg.exe" if sys.platform.startswith("win") else "tg"

    if env_flag_enabled("TG_DISABLE_NATIVE_TG"):
        return None

    # Priority 1: Exact explicit override
    env_override = os.environ.get("TG_NATIVE_TG_BINARY") or os.environ.get("TG_MCP_TG_BINARY")
    if env_override:
        p = Path(env_override).expanduser()
        try:
            if p.is_file():
                # A batch file would pass search patterns and paths through cmd.exe.
                if refusal := batch_override_error():
                    raise BatchOverrideError(refusal)
                return p.resolve()
        except BatchOverrideError:
            raise
        except OSError as exc:
            raise FileNotFoundError(f"Configured binary {p} is not accessible.") from exc
        raise FileNotFoundError(f"Configured binary {p} not found.")

    expected_version = _expected_tg_version()

    # Priority 2: compatible in-tree build. Stale in-tree binaries are ignored
    # unless pinned explicitly with TG_NATIVE_TG_BINARY/TG_MCP_TG_BINARY.
    for candidate in _in_tree_native_tg_candidates(repo_root=repo_root, binary_name=binary_name):
        if _native_candidate_matches_current_package(candidate, expected_version=expected_version):
            return candidate

    # Priority 3: PATH installations. Scan every candidate so a Python
    # console-entrypoint shim in an active repo venv cannot hide a later
    # managed native front door.
    for resolved in _path_binary_candidates(binary_name):
        if not _looks_like_python_scripts_launcher(
            resolved
        ) and _native_candidate_matches_current_package(
            resolved, expected_version=expected_version
        ):
            return resolved

    tensor_grep_binary_name = "tensor-grep" + (".exe" if sys.platform.startswith("win") else "")
    for resolved in _path_binary_candidates(tensor_grep_binary_name):
        if not _looks_like_python_scripts_launcher(
            resolved
        ) and _native_candidate_matches_current_package(
            resolved, expected_version=expected_version
        ):
            return resolved

    return None


# --- GPU-P0-1 (#171): WSL native-binary path-domain bridging ----------------------------------
#
# On WSL, resolve_native_tg_binary() can return a Windows-target binary: an explicit
# TG_NATIVE_TG_BINARY override pointing at a `.exe`, or an in-tree `tg.exe` produced by a
# Windows-side `cargo build` against a repo checkout shared over a `/mnt/<drive>/...` mount. In
# EVERY such case the binary carries the `.exe` suffix -- a Windows PE is not executable via the
# Win32 loader or the WSL binfmt interop handler without it. The GPU doctor/agent probes write a
# sentinel file under a Linux TemporaryDirectory (a `/tmp/...`-style path) and pass it as argv to
# that binary. A Windows PE cannot resolve a `/tmp/...` path -- a different filesystem namespace --
# so the probe fails with a structured `path_not_found` from the native binary, which reads as "no
# GPU support" even when the GPU route itself may be fine. These helpers detect that mismatch and
# bridge it via `wslpath`, so the doctor probe (cli/main.py) and the agent probe
# (cli/agent_capsule.py) share ONE implementation instead of two divergent copies.
#
# The detection keys on the `.exe` suffix ALONE, deliberately NOT on a `/mnt/<drive>/` location:
# a WSL user who checks the repo out on a Windows drive and runs the LINUX `maturin develop` /
# `cargo build` there gets a genuine Linux ELF at `/mnt/c/.../rust_core/target/release/tg` (no
# `.exe`), which the default resolver returns (it looks for `tg`, not `tg.exe`, on Linux). That
# ELF is same-domain -- it opens the `/tmp` sentinel fine -- so translating its path would BREAK a
# working config. The `.exe` suffix is both necessary and sufficient for a real Windows target.

#: Base GPU probe timeout (seconds) when host and resolved binary share a filesystem domain.
DEFAULT_GPU_PROBE_TIMEOUT_S = 2.0

#: Floor applied when the resolved native binary is cross-domain (WSL host, Windows binary) -- a
#: WSL -> Windows exec crosses an interop boundary that can legitimately exceed the same-domain
#: default.
CROSS_DOMAIN_GPU_PROBE_TIMEOUT_S = 6.0

_WSLPATH_TRANSLATE_TIMEOUT_S = 2.0


def is_wsl_host() -> bool:
    """True when this process is running inside a WSL (1 or 2) Linux environment.

    This is a NARROWER check than "any Linux box" -- it only adds the "genuinely WSL" signal on
    top of the `sys.platform.startswith("linux")` gate already applied by callers, so a
    `.exe`-suffixed path used by an unrelated fixture on a bare Linux CI runner (no WSL) is never
    misread as a real WSL path-domain mismatch. `WSL_DISTRO_NAME`/`WSL_INTEROP` are set by WSL
    itself in every real WSL session and are the standard, filesystem-read-free way to detect it;
    `/run/WSL` (also used by `core.hardware.device_detect`) is the fallback for a stripped
    subprocess environment that dropped those variables. `/proc/version` containing "microsoft"
    (case-insensitive) is the canonical fallback for a fully stripped environment where a wrapper
    or service dropped both env vars AND has no `/run/WSL` -- every WSL1/WSL2 kernel stamps this
    string (e.g. "Linux version 6.6.87.2-microsoft-standard-WSL2"), and standard non-WSL Linux
    kernels do not -- and even a rare false-positive degrades to an honest `path_domain_mismatch`
    via the downstream `wslpath` fail-closed guard, never a wrong argv. The read is wrapped fail-closed:
    any OSError (missing file, permission denied, etc.) is treated as "not WSL" rather than
    raising.
    """
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    if os.path.exists("/run/WSL"):
        return True
    return _kernel_reports_wsl()


def _kernel_reports_wsl() -> bool:
    """The `/proc/version` "microsoft" kernel-stamp fallback of ``is_wsl_host`` (fail-closed).

    Its own seam because the stamp is a property of the HOST KERNEL, not the process: a Linux
    container on Docker Desktop runs on the WSL2 kernel and reports it too. Tests pin it off by
    default (tests/conftest.py) so a suite's verdict does not depend on which kernel it runs on.
    """
    try:
        with open("/proc/version", encoding="utf-8", errors="replace") as fh:
            return "microsoft" in fh.read().lower()
    except OSError:
        return False


def native_binary_targets_windows(binary: Path | str) -> bool:
    """True when `binary` is a Windows-target executable, keyed on the `.exe` suffix ALONE.

    The `.exe` suffix is both necessary and sufficient: a Windows PE cannot be exec'd via the
    Win32 loader or the WSL binfmt interop handler without it, and nothing native to a Linux/macOS
    filesystem carries it. A `/mnt/<drive>/` location is deliberately NOT treated as a Windows
    signal -- a Linux ELF built in-place on a Windows-drive checkout (the default resolver returns
    `/mnt/c/.../tg`, no `.exe`) lives there too and is same-domain, so flagging it would break a
    working WSL config .
    """
    return str(binary).lower().endswith(".exe")


# GPU-P0-1 follow-up : `native_binary_targets_windows()`
# is keyed on the `.exe` suffix of the resolved candidate ITSELF, which is correct for a raw
# binary but blind to the bare-named (`tg`, no extension) POSIX shim that BOTH managed installers
# generate for WSL/git-bash/MSYS shells: `scripts/install.sh`'s staged `bin/tg` heredoc (copied via
# `cp "$INSTALL_DIR/bin/tg" "$SHIM_PATH"` into every `SHIM_DIRS` entry, install.sh:395-401) and
# `scripts/install.ps1`'s `$frontdoorBashContent` (`Write-BashFile -Path $stagingFrontdoorBashPath`
# for the original `.tensor-grep/bin/tg`, then a byte-identical copy into every `$shimDirs` entry
# via `Write-BashFile -Path $bashShimPath -Value $frontdoorBashContent`, install.ps1:837-852). Both
# shims detect WSL via their own `/proc/version` "microsoft" check and then `exec` the real
# `tg.exe` -- but the SHIM itself, not the `.exe` it delegates to, is what
# `resolve_native_tg_binary()` returns on a WSL/Linux host (it looks for a literal `tg`, no
# extension: `binary_name = "tg.exe" if sys.platform.startswith("win") else "tg"` above). The
# `.exe`-suffix check alone therefore reads this shim as same-domain, so the doctor/agent probes
# hand it an untranslated `/tmp/...` path; the shim's real Windows-target child process can't open
# it and returns the native binary's own structured `path_not_found` -- which the doctor then
# reports as the honest-LOOKING but WRONG `failed_probe_path` (same-domain bucket) instead of
# `failed_path_bridging`/`path_domain_mismatch` (verified live: `tg doctor --json` under WSL
# resolved a `~/bin/tg`-class shim (bash script, no `.exe`) that internally `exec`s `tg.exe`).
#
# Two independent signals below, both filesystem-observable from the shim's own resolved path:
#   1. `_native_frontdoor_metadata_targets_windows()` -- the sibling `tg-native-metadata.json`
#      written next to the ORIGINAL front door (`.tensor-grep/bin/tg-native-metadata.json`).
#   2. `_sibling_native_windows_binary_exists()` -- a co-located `tg.exe`. This is the one that
#      actually catches the live repro: install.ps1's `Copy-Item -LiteralPath $nativeFrontdoorPath
#      -Destination $exeShimPath` (line 841) copies a REAL `tg.exe` into every `$shimDirs` entry
#      alongside the bash shim, but does NOT copy `tg-native-metadata.json` there (only the
#      original `.tensor-grep/bin/` gets it) -- so a shim resolved via `~/bin/tg` or
#      `~/.local/bin/tg` (the common case; these, not `.tensor-grep/bin/`, are what installer
#      wiring puts on `$PATH`) has signal 2 but NOT signal 1. Confirmed empirically: on the 's
#      WSL dogfood box, `resolve_native_tg_binary()` resolved exactly such a shimDir copy, and
#      re-running the doctor probe logic against it post-fix (signal 2 present, signal 1 absent)
#      correctly flips `is_cross_domain_native_binary()` to True and the translated path opens
#      cleanly via the real `tg.exe`. Keeping signal 1 too: it survives a `tg.exe` later being
#      deleted out from under an otherwise-intact managed install (the shim's own fallback branch
#      then execs the managed venv's Windows-side `python.exe`, still cross-domain).
def _native_frontdoor_metadata_targets_windows(binary: Path | str) -> bool:
    """True when the sibling `tg-native-metadata.json` records a Windows-target asset.

    Reads `asset_name` (written by the installer next to whatever front-door entry point it
    creates: `tg-windows-amd64-{cpu,nvidia}.exe` vs `tg-linux-amd64-{cpu,nvidia}`/`tg-macos-amd64-
    cpu`) via the existing `native_frontdoor_metadata_path()`/`_read_native_frontdoor_metadata()`
    helpers. Fails closed to False on any miss -- no metadata file, unreadable, malformed, or no
    `asset_name` field -- so this can only ever ADD a cross-domain detection, never remove one.
    """
    try:
        binary_path = binary if isinstance(binary, Path) else Path(binary)
    except TypeError:
        return False
    metadata = _read_native_frontdoor_metadata(binary_path)
    asset_name = metadata.get("native_frontdoor_asset_name")
    return isinstance(asset_name, str) and asset_name.lower().endswith(".exe")


def _sibling_native_windows_binary_exists(binary: Path | str) -> bool:
    """True when a `<name>.exe` file exists alongside `binary` in the same directory.

    Both managed installers place a real copy of the native `tg.exe` in the SAME directory as the
    bare-named POSIX shim that `exec`s it (install.ps1:841's `Copy-Item ... -Destination
    $exeShimPath`; install.sh's `STAGING_NATIVE_BINARY`/shim both live under the same staged
    `bin/`), so this is a filesystem-observable signal independent of whether install-time metadata
    happens to be co-located too (it usually is NOT for the distributed shim-dir copies -- see the
    module comment above). Fails closed to False when `binary` has no name component or the sibling
    does not exist, so this can only ever ADD a cross-domain detection, never remove one.
    """
    try:
        binary_path = binary if isinstance(binary, Path) else Path(binary)
    except TypeError:
        return False
    name = binary_path.name
    if not name:
        return False
    return (binary_path.parent / f"{name}.exe").is_file()


def is_cross_domain_native_binary(binary: Path | str | None) -> bool:
    """True when the host is Linux/WSL but the resolved native `tg` binary targets Windows.

    Requires a Linux host (`sys.platform`), a genuine WSL signal (`is_wsl_host()`), and a
    Windows-shaped target -- the resolved path itself carrying the `.exe` suffix
    (`native_binary_targets_windows()`), OR either of two install-time signals for the bare-named
    POSIX shim case documented above: its sibling metadata naming a Windows asset
    (`_native_frontdoor_metadata_targets_windows()`) or a co-located `tg.exe` on disk
    (`_sibling_native_windows_binary_exists()`). Dropping the WSL-signal check would
    false-positive on any bare Linux CI runner whose test fixtures happen to use a `.exe`-suffixed
    name for unrelated reasons; dropping the platform check would be redundant but harmless. The
    downstream `wslpath` lookup also fails closed (returns None) when unavailable, so even a false
    positive here degrades to the honest `path_domain_mismatch` status rather than a silently wrong
    argv.
    """
    if binary is None:
        return False
    if not sys.platform.startswith("linux"):
        return False
    if not is_wsl_host():
        return False
    return (
        native_binary_targets_windows(binary)
        or _native_frontdoor_metadata_targets_windows(binary)
        or _sibling_native_windows_binary_exists(binary)
    )


def translate_path_for_windows_binary(
    path: Path | str, *, timeout_s: float = _WSLPATH_TRANSLATE_TIMEOUT_S
) -> str | None:
    """Translate a Linux-side path to a form a Windows binary can open, via `wslpath -w`.

    Works both for a path under a drive mount (translates to the Windows drive-letter form) and a
    path purely inside the WSL VM filesystem such as `/tmp/...` (translates to a UNC path served
    over the WSL network redirector, which Windows can read while the distro is running). Returns
    None -- never raises -- when `wslpath` is not on PATH, times out, or exits non-zero, so the
    caller can report a distinct `path_domain_mismatch` status instead of silently handing the
    Windows binary a Linux path it cannot open.
    """
    import shutil

    from tensor_grep.cli.subprocess_policy import decode_protocol_output

    wslpath_bin = shutil.which("wslpath")
    if wslpath_bin is None:
        return None
    try:
        result = subprocess.run(
            # End-of-options sentinel (CWE-88). `path` is caller-supplied -- `agent_capsule.py`
            # hands this the user's search root -- and `-w` takes no value, so `str(path)` is a
            # bare positional.
            #
            # MEASURED, not assumed, because "does this binary honour `--`" is exactly the kind of
            # assumption that makes a sentinel decorative (AGENTS.md: dogfood the real binary):
            #     wslpath -w "-m"      -> prints USAGE; the path was consumed as a flag
            #     wslpath -w -- "-m"   -> prints "-m"; translated as a path
            # So `--` is a real sentinel here, not merely tolerated.
            #
            # This one fails CLOSED (a swallowed path yields a non-zero/empty result -> `None` ->
            # `path_domain_mismatch`), which is why it is lower severity than its siblings -- but a
            # sweep whose members each carry a private severity argument is a sweep nobody can
            # check, so it gets the same treatment as the rest.
            [wslpath_bin, "-w", "--", str(path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=False,
            timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    try:
        translated = decode_protocol_output(result.stdout).removesuffix("\n")
    except UnicodeDecodeError:
        return None
    return translated or None


def gpu_probe_timeout_s(
    *, cross_domain: bool = False, default_s: float = DEFAULT_GPU_PROBE_TIMEOUT_S
) -> float:
    """Resolve the GPU probe subprocess timeout (seconds).

    `TENSOR_GREP_GPU_PROBE_TIMEOUT_S` always wins when set to a valid positive float -- one
    operator-level knob shared by the doctor probe and the agent probe (no divergent copy).
    Absent an override, `default_s` applies unless `cross_domain` is set, in which case the floor
    is raised to at least `CROSS_DOMAIN_GPU_PROBE_TIMEOUT_S` (a WSL -> Windows exec can
    legitimately exceed the same-domain default; #171 GPU-P0-1). Passing the caller's own existing
    default as `default_s` (e.g. the agent capsule's `--gpu-timeout-s`) means an explicit,
    already-generous caller value is never lowered by the cross-domain floor -- only ever raised
    when it would otherwise be too tight.
    """
    raw = os.environ.get("TENSOR_GREP_GPU_PROBE_TIMEOUT_S", "").strip()
    if raw:
        try:
            override = float(raw)
        except ValueError:
            override = 0.0
        if override > 0:
            return override
    if cross_domain:
        return max(default_s, CROSS_DOMAIN_GPU_PROBE_TIMEOUT_S)
    return default_s


def resolve_ripgrep_binary() -> Path | None:
    # The answer depends on where tg stands and what PATH says, so both key the cache.
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    return _find_rg(cwd, os.environ.get("PATH", ""))


@lru_cache(maxsize=8)
def _find_rg(cwd: str, search_path: str) -> Path | None:
    windows = sys.platform.startswith("win")
    binary_name = "rg.exe" if windows else "rg"

    # Priority 1: Explicit override
    if env_override := os.environ.get("TG_RG_PATH"):
        # A bare name is a PATH lookup like `rg` below, never a file in the current directory,
        # and on Windows without an extension it means the .exe.
        if not os.path.dirname(env_override):
            if windows and not os.path.splitext(env_override)[1]:
                env_override += ".exe"
            env_override = resolve_executable_path(env_override) or ""
        p = Path(env_override).expanduser()
        if p.is_file():
            resolved = p.resolve()
            if not is_batch_file(str(p)):
                return resolved
            import logging

            logging.getLogger(__name__).warning(
                "ignoring TG_RG_PATH: %s is a batch file, not a program", resolved
            )

    # Priority 2: PATH. For explicit rg-compatible passthrough, prefer the same rg that
    # caller gets from the shell so JSON event ordering and version-specific behavior
    # match the user's baseline. Bundled rg remains the fallback when PATH has none.
    if which_rg := resolve_executable_path(binary_name):
        resolved = Path(which_rg).resolve()  # after links: rg.exe may point at a script
        if not is_batch_file(str(resolved)):
            return resolved

    # Priority 3: In-tree bundled binary
    repo_root = _repo_root()
    if sys.platform.startswith("win"):
        dev_path = repo_root / "benchmarks" / "ripgrep-14.1.0-x86_64-pc-windows-msvc" / "rg.exe"
    elif sys.platform.startswith("darwin"):
        dev_path = repo_root / "benchmarks" / "ripgrep-14.1.0-x86_64-apple-darwin" / "rg"
    else:
        dev_path = repo_root / "benchmarks" / "ripgrep-14.1.0-x86_64-unknown-linux-musl" / "rg"

    if dev_path.is_file():
        return dev_path.resolve()

    return None


resolve_ripgrep_binary.cache_clear = _find_rg.cache_clear  # type: ignore[attr-defined]
