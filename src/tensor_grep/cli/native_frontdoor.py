"""The managed native front door: PyPI version discovery, asset install, Windows launcher repair.

Split out of `cli/main.py` (see `cli/_main_binding.py`). It owns verified asset installation,
managed metadata, Windows launcher repair, PATH ordering, and scheduled background refresh.
`_self` is `cli/main.py`'s module object; symbols remaining there go through it so tests can patch
subprocesses, download limits, and re-exported doctor helpers consistently.
Read `cli/_main_binding`'s docstring before adding a bare cross-module reference.
"""

import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import typer

from tensor_grep.cli._index_lock import atomic_write_bytes_anchored, atomic_write_bytes_confined
from tensor_grep.cli._main_binding import _self as _self
from tensor_grep.cli.freshness_process import capture_probe as _capture_freshness_probe
from tensor_grep.cli.managed_runtime_activation import (
    _ACTIVATION_WORKER_PROGRAM as _ACTIVATION_WORKER_PROGRAM,
)
from tensor_grep.cli.managed_runtime_selection import (  # noqa: F401 - compatibility facade
    ManagedRuntimeSelection,
    encode_selection,
)
from tensor_grep.cli.native_download_stream import download_bytes as _download_bytes
from tensor_grep.cli.native_download_stream import (
    download_to_open_file as _download_to_open_file,
)
from tensor_grep.cli.native_download_stream import isolated_subprocess_environment
from tensor_grep.cli.runtime_paths import native_frontdoor_metadata_path
from tensor_grep.cli.subprocess_policy import decode_diagnostic_output, decode_protocol_output
from tensor_grep.cli.windows_parent_process import (
    _canonical_windows_path,  # noqa: F401 - compatibility facade
    _open_native_parent_handle,  # noqa: F401 - compatibility facade
)
from tensor_grep.io import confined

_PYPI_JSON_URL = "https://pypi.org/pypi/tensor-grep/json"
_LOGGER = logging.getLogger(__name__)
_PYPI_SIMPLE_URL = "https://pypi.org/simple/tensor-grep/"
_PYPI_SIMPLE_VERSION_RE = re.compile(
    r"tensor[-_]?grep-([0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc|dev|post)[0-9]+)?)",
    re.IGNORECASE,
)
_PYPI_SIMPLE_ANCHOR_RE = re.compile(
    r"<a\b(?P<attrs>[^>]*)>(?P<body>.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_NATIVE_FRONTDOOR_FLAVOR_ENV = "TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR"
_NATIVE_FRONTDOOR_REQUESTED_FLAVOR_ENV = "TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR"
_NATIVE_CHECKSUMS_MAX_BYTES = 1024 * 1024
_NATIVE_CHECKSUMS_DEADLINE_SECONDS = 30.0
_NATIVE_ASSET_DEADLINE_SECONDS = 120.0
_TARGET_VERSION_PROBE_TIMEOUT_SECONDS = 30.0
_NATIVE_METADATA_MAX_BYTES = 64 * 1024


@dataclass(frozen=True)
class _NativeFrontdoorAssetCandidate:
    flavor: str
    asset_name: str


@dataclass(frozen=True)
class _NativeFrontdoorInstallResult:
    url: str
    flavor: str
    asset_name: str
    requested_flavor: str = "cpu"
    downgrade_reason: str | None = None


@dataclass
class _NativePublicationTarget:
    """A bounded preimage plus the identities required for safe rollback."""

    root: Path
    path: Path
    parent_identity: tuple[int, int]
    previous_identity: tuple[int, int] | None
    previous_bytes: bytes | None
    previous_mode: int | None
    managed_parent: str | None = None
    published_identity: tuple[int, int] | None = None


@dataclass(frozen=True)
class ManagedWindowsRuntimeInstall:
    generation: str
    version: str
    install_method: str
    native_flavor: str
    activation_pending: bool = False
    activation_log: Path | None = None


@dataclass(frozen=True)
class _WindowsStalePythonLauncher:
    path: Path
    python_executable: Path
    version: str | None
    package_version: str | None


@dataclass(frozen=True)
class _WindowsUnownedPythonLauncher:
    path: Path
    version: str | None


def _version_sort_key(version: str) -> tuple[tuple[int, int | str], ...]:
    parts = re.findall(r"\d+|[A-Za-z]+", version)
    key: list[tuple[int, int | str]] = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return tuple(key)


def _is_version_newer(candidate: str, current: str) -> bool:
    return _version_sort_key(candidate) > _version_sort_key(current)


def _highest_tensor_grep_version(versions: list[str]) -> str | None:
    normalized = sorted({version.strip() for version in versions if version.strip()})
    if not normalized:
        return None
    stable_versions = [
        version for version in normalized if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version)
    ]
    return max(stable_versions or normalized, key=_version_sort_key)


def _candidate_versions_from_pypi_json(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return []
    candidates: list[str] = []
    releases = payload.get("releases")
    if isinstance(releases, dict):
        for version, release_files in releases.items():
            if not isinstance(version, str):
                continue
            if isinstance(release_files, list):
                if not release_files:
                    continue
                if all(
                    isinstance(file_payload, dict) and file_payload.get("yanked") is True
                    for file_payload in release_files
                ):
                    continue
            candidates.append(version)

    info = payload.get("info")
    info_version = info.get("version") if isinstance(info, dict) else None
    if isinstance(info_version, str) and info_version not in candidates:
        release_files = releases.get(info_version) if isinstance(releases, dict) else None
        if not isinstance(release_files, list) or any(
            not (isinstance(file_payload, dict) and file_payload.get("yanked") is True)
            for file_payload in release_files
        ):
            candidates.append(info_version)
    return candidates


def _candidate_versions_from_pypi_simple_index(simple_index: str) -> list[str]:
    import html

    candidates: list[str] = []
    for match in _PYPI_SIMPLE_ANCHOR_RE.finditer(simple_index):
        attrs = match.group("attrs")
        if re.search(r"(?:^|\s)data-yanked(?:\s|=|$)", attrs, re.IGNORECASE):
            continue
        body = re.sub(r"<[^>]+>", "", match.group("body"))
        candidates.extend(_PYPI_SIMPLE_VERSION_RE.findall(html.unescape(body)))
    return candidates


def _candidate_versions_from_pip_index_output(output: str) -> list[str]:
    candidates: list[str] = []
    version_pattern = r"[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc|dev|post)[0-9]+)?"
    for raw_line in output.splitlines():
        line = raw_line.strip()
        package_match = re.search(rf"\btensor-grep\s+\(({version_pattern})\)", line, re.IGNORECASE)
        if package_match:
            candidates.append(package_match.group(1))
        if re.match(r"(?i)^(?:available versions|latest)\s*:", line):
            candidates.extend(re.findall(version_pattern, line))
    return candidates


def _candidate_versions_from_pip_index(timeout_seconds: float) -> list[str]:
    from tensor_grep.cli.pip_isolation import config_blind_pip_command
    from tensor_grep.cli.subprocess_policy import decode_protocol_output

    try:
        stdout, stderr = _capture_freshness_probe(
            config_blind_pip_command(
                sys.executable,
                [
                    "index",
                    "versions",
                    "tensor-grep",
                    "--no-cache-dir",
                    "--index-url",
                    "https://pypi.org/simple",
                ],
            ),
            timeout_seconds=timeout_seconds,
            env=isolated_subprocess_environment(sys.executable),
        )
        # Both streams are parsed for versions, so neither is merely diagnostic text.
        output = "\n".join(decode_protocol_output(part) for part in (stdout, stderr))
    except Exception:
        _LOGGER.debug("doctor freshness pip-index probe failed", exc_info=True)
        return []
    return _candidate_versions_from_pip_index_output(output)


def _candidate_versions_from_pypi_indices(
    timeout_seconds: float, headers: dict[str, str]
) -> list[str]:
    # A killable child bounds DNS and trickling responses and retains partial evidence.
    request = {
        "timeout_seconds": timeout_seconds,
        "urls": [_PYPI_JSON_URL, _PYPI_SIMPLE_URL],
        "headers": headers,
    }
    output: bytes | str | None = None
    try:
        output, _ = _capture_freshness_probe(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                "-c",
                "import runpy,sys; sys.path.insert(0, sys.argv.pop(1)); "
                "runpy.run_module('tensor_grep.cli.pypi_probe', run_name='__main__')",
                str(Path(__file__).resolve().parents[2]),
                json.dumps(request),
            ],
            timeout_seconds=timeout_seconds,
            env=isolated_subprocess_environment(sys.executable),
        )
    except OSError:
        _LOGGER.debug("doctor freshness HTTP worker failed", exc_info=True)
    candidates: list[str] = []
    # Ignore an incomplete final record and reject excess output.
    if output is None or len(output) > 8192:
        return candidates
    for line in output.splitlines():
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            _LOGGER.debug("doctor freshness HTTP stage: %s", event)
            version = event.get("version")
            if isinstance(version, str) and len(version) <= 64:
                candidates.append(version)
        except (ValueError, UnicodeDecodeError):
            continue
    return candidates


def _latest_pypi_tensor_grep_version(timeout_seconds: float = 15.0) -> str | None:
    """Best-effort latest-version probe that avoids trusting one stale PyPI cache surface.

    `TG_DOCTOR_OFFLINE=1` short-circuits to None (a documented escape hatch: forces doctor's
    freshness signal to 'unknown_pypi' instead of making a network call — used by tests and
    genuinely-offline runs; it is NOT a silent 'clean', it disables the probe)."""
    if os.environ.get("TG_DOCTOR_OFFLINE") == "1":
        return None
    # Share one monotonic budget while retaining the best completed observation.
    deadline = time.monotonic() + timeout_seconds
    candidates: list[str] = []
    headers = {
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "User-Agent": f"tensor-grep/{_self._cli_package_version()}",
    }

    remaining = deadline - time.monotonic()
    if remaining > 0:
        candidates.extend(_candidate_versions_from_pypi_indices(remaining, headers))

    started = time.monotonic()
    remaining = deadline - started
    if remaining > 0:
        candidates.extend(_candidate_versions_from_pip_index(remaining))
        _LOGGER.debug("doctor freshness pip-index took %.3fs", time.monotonic() - started)
    else:
        _LOGGER.debug("doctor freshness shared budget exhausted")

    return _highest_tensor_grep_version(candidates)


def _verify_target_python_tensor_grep_version(python_executable: str) -> str:
    probe_code = "import importlib.metadata as m; print(m.version('tensor-grep'))"
    try:
        result = _self.subprocess.run(
            [python_executable, "-I", "-c", probe_code],
            capture_output=True,
            text=False,
            check=True,
            env=isolated_subprocess_environment(python_executable),
            timeout=_TARGET_VERSION_PROBE_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"post-upgrade verification failed: {exc}") from exc
    except _self.subprocess.CalledProcessError as exc:
        stderr = decode_diagnostic_output(exc.stderr).strip()
        stdout = decode_diagnostic_output(exc.stdout).strip()
        combined = stderr or stdout or str(exc)
        raise RuntimeError(f"post-upgrade verification failed: {combined}") from exc
    except _self.subprocess.TimeoutExpired as exc:
        raise RuntimeError("post-upgrade verification exceeded its 30s deadline") from exc

    try:
        version = decode_protocol_output(result.stdout).strip().splitlines()
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            "post-upgrade verification returned invalid UTF-8 version output"
        ) from exc
    if not version:
        raise RuntimeError("post-upgrade verification failed: no tensor-grep version reported")
    return version[-1].strip()


def _normalize_native_frontdoor_flavor(raw: str | None) -> str | None:
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized in {"nvidia", "cuda"}:
        return "nvidia"
    if normalized == "cpu":
        return "cpu"
    return None


def _requested_native_frontdoor_flavor() -> str:
    for env_name in (
        _NATIVE_FRONTDOOR_FLAVOR_ENV,
        _NATIVE_FRONTDOOR_REQUESTED_FLAVOR_ENV,
    ):
        flavor = _normalize_native_frontdoor_flavor(os.environ.get(env_name))
        if flavor is not None:
            return flavor
    return "cpu"


def _native_frontdoor_asset_candidates() -> list[_NativeFrontdoorAssetCandidate]:
    import platform

    machine = platform.machine().lower()
    if machine not in {"amd64", "x86_64"}:
        return []
    cpu_asset_name: str | None = None
    nvidia_asset_name: str | None = None
    if sys.platform.startswith("win"):
        cpu_asset_name = "tg-windows-amd64-cpu.exe"
        nvidia_asset_name = "tg-windows-amd64-nvidia.exe"
    elif sys.platform.startswith("linux"):
        cpu_asset_name = "tg-linux-amd64-cpu"
        nvidia_asset_name = "tg-linux-amd64-nvidia"
    elif sys.platform.startswith("darwin"):
        cpu_asset_name = "tg-macos-amd64-cpu"

    candidates: list[_NativeFrontdoorAssetCandidate] = []
    if _requested_native_frontdoor_flavor() == "nvidia" and nvidia_asset_name is not None:
        candidates.append(
            _NativeFrontdoorAssetCandidate(
                flavor="nvidia",
                asset_name=nvidia_asset_name,
            )
        )
    if cpu_asset_name is not None:
        candidates.append(_NativeFrontdoorAssetCandidate(flavor="cpu", asset_name=cpu_asset_name))
    return candidates


def _native_frontdoor_download_candidates(
    version: str,
) -> list[tuple[_NativeFrontdoorAssetCandidate, str]]:
    return [
        (
            candidate,
            "https://github.com/oimiragieo/tensor-grep/releases/download/"
            f"v{version}/{candidate.asset_name}",
        )
        for candidate in _native_frontdoor_asset_candidates()
    ]


def _managed_native_frontdoor_path_from_env() -> Path | None:
    """Resolve the writable front door from the verified running managed runtime.

    The compatibility name remains private-call stable, but environment paths are read/execute
    hints only and never grant installer write authority.
    """
    if not sys.platform.startswith("win"):
        try:
            executable = Path(sys.executable).expanduser().absolute()
        except (AttributeError, OSError, RuntimeError):
            return None
        bin_dir = executable.parent
        venv = bin_dir.parent
        install_root = venv.parent
        if (
            bin_dir.name != "bin"
            or venv.name != ".venv"
            or install_root.name != ".tensor-grep"
            or not executable.name.casefold().startswith("python")
        ):
            return None
        return install_root / "bin" / "tg-native"
    try:
        install_root = managed_windows_install_root(sys.executable)
    except (AttributeError, OSError, RuntimeError):
        return None
    return install_root / "bin" / "tg.exe" if install_root is not None else None


def _managed_native_frontdoor_path() -> Path | None:
    native_path = _managed_native_frontdoor_path_from_env()
    return native_path if native_path is not None and native_path.is_file() else None


def _download_native_frontdoor_asset(
    url: str, destination: Path, *, retain_guard: bool = False
) -> int | None:
    from tensor_grep.cli.native_download_guard import (
        NativeDownloadCleanupError,
        acquire_guard,
        dispose_guarded,
    )

    # Create exclusively with a private Windows DACL and stream through the held descriptor.
    if sys.platform == "win32" and os.name == "nt" and retain_guard:
        from tensor_grep.cli import session_daemon_winsec as winsec
        from tensor_grep.io import windows_publication

        sid = winsec.current_user_sid()
        if sid is None:
            raise NativeDownloadCleanupError("native download owner identity is unavailable")
        fd = windows_publication.open_temporary(destination, restrict_to_sid=sid)
    else:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(destination, flags, 0o600)
    guard: int | None = None
    transfer_error: BaseException | None = None
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as output:
                deadline = time.monotonic() + _NATIVE_ASSET_DEADLINE_SECONDS
                _download_to_open_file(
                    url,
                    output.fileno(),
                    max_bytes=_self._MAX_NATIVE_ASSET_DOWNLOAD_BYTES,
                    deadline=deadline,
                    label="Native asset",
                    request_timeout=60.0,
                )
        except BaseException as exc:
            transfer_error = exc
            raise
        finally:
            try:
                if retain_guard or sys.platform == "win32":
                    try:
                        guard = acquire_guard(destination, fd)
                    except Exception as exc:
                        detail = (
                            f" after {type(transfer_error).__name__}"
                            if transfer_error is not None
                            else ""
                        )
                        raise NativeDownloadCleanupError(
                            f"native download failed{detail}; cleanup unverified; temporary may remain"
                        ) from exc
            finally:
                previous_error = sys.exception()
                try:
                    os.close(fd)
                except OSError as close_error:
                    previous = f"; previous failure: {previous_error}" if previous_error else ""
                    raise NativeDownloadCleanupError(
                        f"native writer close failed; cleanup unverified; temporary may remain"
                        f"{previous}: {close_error}"
                    ) from close_error
    except BaseException as exc:
        if guard is not None:
            state = f"after {type(exc).__name__}"
            if isinstance(exc, NativeDownloadCleanupError):
                state += f": {exc}"
            dispose_guarded(destination, guard, state=state)
        elif not retain_guard and sys.platform != "win32":
            destination.unlink(missing_ok=True)
        raise
    if retain_guard:
        return guard
    if guard is not None:
        os.close(guard)
    return None


def _native_frontdoor_checksums_url(version: str) -> str:
    return f"https://github.com/oimiragieo/tensor-grep/releases/download/v{version}/CHECKSUMS.txt"


def _fetch_native_frontdoor_checksums(version: str) -> str | None:
    """Fetch the published CHECKSUMS.txt manifest for a release, or None if unavailable."""
    url = _native_frontdoor_checksums_url(version)
    try:
        deadline = time.monotonic() + _NATIVE_CHECKSUMS_DEADLINE_SECONDS
        raw = _download_bytes(
            url,
            max_bytes=_NATIVE_CHECKSUMS_MAX_BYTES,
            deadline=deadline,
            label="Native checksums",
            request_timeout=30.0,
        )
        return raw.decode("utf-8")
    except Exception:
        return None


def _expected_asset_sha256(checksums_text: str, asset_name: str) -> str | None:
    """Look up an asset's SHA-256 in a CHECKSUMS.txt manifest."""
    for raw_line in checksums_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        digest, name = parts[0], parts[-1]
        if name.lstrip("*") == asset_name:
            return digest.lower()
    return None


def _native_frontdoor_checksum_error(
    asset_path: Path, asset_name: str, checksums_text: str
) -> str | None:
    """Check the published SHA-256, refusing unlisted downloads."""
    import hashlib

    expected = _self._expected_asset_sha256(checksums_text, asset_name)
    if not expected:
        return f"no published checksum for {asset_name}; refusing to trust the download"
    actual = hashlib.sha256(asset_path.read_bytes()).hexdigest().lower()
    if actual != expected:
        return f"checksum mismatch for {asset_name} (expected {expected}, got {actual})"
    return None


def _native_frontdoor_download_error_for_flavor(
    download_errors: list[str], flavor: str
) -> str | None:
    """Return the first download error for this flavor, if one was attempted."""
    prefix = f"{flavor} asset"
    for error in download_errors:
        if error.startswith(prefix):
            return error
    return None


def _native_frontdoor_downgrade_reason(
    *, requested_flavor: str, installed_flavor: str, download_errors: list[str]
) -> str | None:
    """Explain a flavor downgrade, or return None when the request was met."""
    if installed_flavor == requested_flavor:
        return None
    reason = _native_frontdoor_download_error_for_flavor(download_errors, requested_flavor)
    if reason is not None:
        return reason
    return f"no {requested_flavor.upper()} asset is published for this platform"


def _native_tg_version_from_verified_bytes(data: bytes, test_path: Path) -> str | None:
    """Execute a privately pinned copy so a pathname swap cannot change the probe."""
    from tensor_grep.cli import runtime_paths
    from tensor_grep.cli.frontdoor_hops import probe_env

    # Preserve patched unit seams while keeping the exact runtime_paths production path.
    if _self._native_tg_version is not runtime_paths._native_tg_version:
        return _self._native_tg_version(test_path)
    if sys.platform == "win32" and os.name == "nt":
        from tensor_grep.cli import session_daemon_winsec as winsec
        from tensor_grep.io import windows_publication

        sid = winsec.current_user_sid()
        if sid is None:
            return None
        with tempfile.TemporaryDirectory(prefix="tensor-grep-native-probe-") as temporary:
            parent = Path(temporary)
            parent_handle = winsec.open_no_follow(str(parent), directory=True, share=1)
            if parent_handle is None:
                return None
            descriptor: int | None = None
            pinned_ro: int | None = None
            try:
                candidate = parent / "tg-probe.exe"
                descriptor = windows_publication.open_temporary(candidate, restrict_to_sid=sid)
                with os.fdopen(descriptor, "wb", closefd=False) as output:
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                writable, descriptor = descriptor, None
                pinned_ro = windows_publication.reopen_read_only_pinned(writable)
                return _self._native_tg_version(candidate)
            finally:
                if pinned_ro is not None:
                    os.close(pinned_ro)
                if descriptor is not None:
                    windows_publication.close_discarded(descriptor)
                winsec.close_handle(parent_handle)
    child_env = probe_env()
    if child_env is None:
        return None
    try:
        with tempfile.TemporaryFile() as executable:
            executable.write(data)
            executable.flush()
            fchmod = getattr(os, "fchmod", None)
            if fchmod is None:
                return None
            fchmod(executable.fileno(), 0o700)
            executable.seek(0)
            descriptor_path = (
                Path(f"/proc/self/fd/{executable.fileno()}")
                if sys.platform.startswith("linux")
                else Path(f"/dev/fd/{executable.fileno()}")
            )
            result = _self.subprocess.run(
                [str(descriptor_path), "--version"],
                env=child_env,
                stdin=_self.subprocess.DEVNULL,
                capture_output=True,
                text=False,
                timeout=2,
                pass_fds=(executable.fileno(),),
            )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        stdout = decode_protocol_output(result.stdout)
    except UnicodeDecodeError:
        return None
    return next((line.strip() for line in stdout.splitlines() if line.strip()), None)


def _capture_native_publication_target(
    path: Path,
    *,
    max_bytes: int,
    managed_parent: str | None = None,
) -> _NativePublicationTarget:
    """Snapshot one regular, single-link target without trusting a later path lookup."""
    path = Path(os.path.abspath(path))
    root = path.parent
    parent_identity = confined.confined_parent_identity(root, path)
    previous_identity: tuple[int, int] | None = None
    previous_bytes: bytes | None = None
    previous_mode: int | None = None
    if os.path.lexists(path):
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != 1
        ):
            raise OSError(f"native publication refuses linked target: {path}")
        if info.st_size > max_bytes:
            raise OSError(f"native publication target exceeds {max_bytes} bytes: {path}")
        previous_identity = (info.st_dev, info.st_ino)
        previous_mode = stat.S_IMODE(info.st_mode) if os.name != "nt" else None
        previous_bytes = confined.read_confined(
            root,
            path,
            max_bytes,
            require_single_link=True,
        )
        current = path.lstat()
        if (
            (current.st_dev, current.st_ino) != previous_identity
            or current.st_nlink != 1
            or (previous_mode is not None and stat.S_IMODE(current.st_mode) != previous_mode)
        ):
            raise OSError(f"native publication target changed during snapshot: {path}")
    if confined.confined_parent_identity(root, path) != parent_identity:
        raise OSError(f"native publication parent changed during snapshot: {path.parent}")
    return _NativePublicationTarget(
        root=root,
        path=path,
        parent_identity=parent_identity,
        previous_identity=previous_identity,
        previous_bytes=previous_bytes,
        previous_mode=previous_mode,
        managed_parent=managed_parent,
    )


def _capture_owned_native_temporary(path: Path) -> tuple[Path, tuple[int, int], tuple[int, int]]:
    """Bind later temporary cleanup to the parent and leaf created by this attempt."""
    path = Path(os.path.abspath(path))
    root = path.parent
    parent_identity = confined.confined_parent_identity(root, path)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_nlink != 1
    ):
        raise OSError(f"native download temporary is not a private regular file: {path}")
    file_identity = (info.st_dev, info.st_ino)
    if confined.confined_parent_identity(root, path) != parent_identity:
        raise OSError(f"native download temporary parent changed: {path.parent}")
    return root, parent_identity, file_identity


def _verify_owned_native_temporary(
    path: Path,
    receipt: tuple[Path, tuple[int, int], tuple[int, int]],
) -> None:
    root, parent_identity, file_identity = receipt
    if confined.confined_parent_identity(root, path) != parent_identity:
        raise OSError(f"native download temporary parent changed: {path.parent}")
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_nlink != 1
        or (info.st_dev, info.st_ino) != file_identity
    ):
        raise OSError(f"native download temporary leaf changed: {path}")


def _publish_native_publication_target(
    target: _NativePublicationTarget,
    data: bytes,
    *,
    mode: int | None = None,
) -> tuple[int, int]:
    """Publish one transaction member and retain the new leaf's identity receipt."""

    def _prepare_temporary(descriptor: int, _temporary: Path) -> None:
        if mode is not None:
            fchmod = getattr(os, "fchmod", None)
            if fchmod is None:
                raise OSError("native publication cannot set executable mode on this platform")
            fchmod(descriptor, mode)

    def _record_publication() -> None:
        # ``publish_confined`` invokes this immediately after the rename/link, before any
        # post-publication verification can raise. The finally path therefore always knows
        # which exact leaf it may roll back.
        if target.published_identity is None:
            raise OSError("native publication identity was not captured before publication")

    published_identity: tuple[int, int] | None = None

    def _capture_identity(descriptor: int, _temporary: Path) -> None:
        nonlocal published_identity
        info = os.fstat(descriptor)
        published_identity = (info.st_dev, info.st_ino)
        _prepare_temporary(descriptor, _temporary)
        if target.managed_parent is not None:
            _validate_managed_publication_descriptor(
                descriptor,
                target.managed_parent,
                _temporary.name,
            )

    def _commit_identity() -> None:
        target.published_identity = published_identity
        _record_publication()

    try:
        identity = atomic_write_bytes_confined(
            target.root,
            target.path,
            data,
            replace=target.previous_identity is not None,
            expected_parent_identity=target.parent_identity,
            expected_file_identity=target.previous_identity,
            temp_ready=_capture_identity,
            after_publish=_commit_identity,
        )
    except BaseException as publication_error:
        # An asynchronous exception can arrive after the rename/link but before
        # ``after_publish`` records the receipt. Reconcile only the exact prepared inode under
        # the pinned parent; rollback may then touch that object and no replacement.
        if target.published_identity is None and published_identity is not None:
            try:
                info = target.path.lstat()
                if (
                    confined.confined_parent_identity(target.root, target.path)
                    == target.parent_identity
                    and stat.S_ISREG(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & 0x400
                    and info.st_nlink == 1
                    and (info.st_dev, info.st_ino) == published_identity
                ):
                    target.published_identity = published_identity
            except BaseException as reconciliation_error:
                publication_error.add_note(
                    "native publication receipt reconciliation failed: "
                    f"{type(reconciliation_error).__name__}: {reconciliation_error}"
                )
        raise
    if target.published_identity != identity:
        raise OSError("native publication returned a different identity receipt")
    return identity


def _rollback_native_publication_target(target: _NativePublicationTarget) -> None:
    """Restore one transaction member only while its published identities still match."""
    published_identity = target.published_identity
    if published_identity is None:
        return
    if target.previous_bytes is None:
        confined.unlink_confined(
            target.root,
            target.path,
            expected_parent_identity=target.parent_identity,
            expected_file_identity=published_identity,
        )
        target.published_identity = None
        return
    _publish_native_publication_target(
        _NativePublicationTarget(
            root=target.root,
            path=target.path,
            parent_identity=target.parent_identity,
            previous_identity=published_identity,
            previous_bytes=None,
            previous_mode=None,
            managed_parent=target.managed_parent,
        ),
        target.previous_bytes,
        mode=target.previous_mode,
    )
    target.published_identity = None


def _verify_native_publication_target(target: _NativePublicationTarget) -> None:
    published_identity = target.published_identity
    if published_identity is None:
        raise OSError(f"native publication has no identity receipt: {target.path}")
    if confined.confined_parent_identity(target.root, target.path) != target.parent_identity:
        raise OSError(f"native publication parent changed: {target.path.parent}")
    info = target.path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_nlink != 1
        or (info.st_dev, info.st_ino) != published_identity
    ):
        raise OSError(f"native publication leaf changed: {target.path}")
    if target.managed_parent is not None:
        from tensor_grep.cli import session_daemon_winsec as winsec

        handle = winsec.open_no_follow(str(target.path), share=1)
        if handle is None:
            raise OSError(f"managed native publication cannot be pinned: {target.path}")
        try:
            _validate_managed_leaf_handle(
                handle,
                target.managed_parent,
                target.path.name,
            )
        finally:
            winsec.close_handle(handle)


def _read_native_publication_target(target: _NativePublicationTarget, *, max_bytes: int) -> bytes:
    _verify_native_publication_target(target)
    data = confined.read_confined(
        target.root,
        target.path,
        max_bytes,
        require_single_link=True,
    )
    _verify_native_publication_target(target)
    return data


def _rollback_native_publication_transaction(
    targets: list[_NativePublicationTarget],
    original: BaseException,
) -> None:
    failures: list[BaseException] = []
    for target in reversed(targets):
        try:
            _rollback_native_publication_target(target)
        except BaseException as rollback_error:
            rollback_error.add_note(f"while rolling back native publication target {target.path}")
            failures.append(rollback_error)
    if failures:
        raise BaseExceptionGroup("native publication rollback failed", failures) from original


def _native_frontdoor_metadata_bytes(
    *, version: str, candidate: _NativeFrontdoorAssetCandidate
) -> bytes:
    metadata = {
        "artifact": "tensor_grep_native_frontdoor_metadata",
        "asset_flavor": candidate.flavor,
        "asset_name": candidate.asset_name,
        "requested_asset_flavor": _requested_native_frontdoor_flavor(),
        "version": version,
    }
    return (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _write_native_frontdoor_metadata(
    destination: Path,
    *,
    version: str,
    candidate: _NativeFrontdoorAssetCandidate,
    _transaction_target: _NativePublicationTarget | None = None,
) -> tuple[int, int] | None:
    payload = _native_frontdoor_metadata_bytes(version=version, candidate=candidate)
    if _transaction_target is not None:
        return _publish_native_publication_target(_transaction_target, payload)
    # The predictable sidecar path requires the shared symlink-refusing publisher.
    atomic_write_bytes_anchored(
        native_frontdoor_metadata_path(destination),
        payload,
    )
    return None


def _install_release_native_frontdoor(
    version: str,
    destination: Path,
    *,
    verify_destination: bool = True,
    _managed_source: bool = False,
    _fresh_destination: bool = False,
    _managed_held: ExitStack | None = None,
) -> _NativeFrontdoorInstallResult:
    if _fresh_destination and (not _managed_source or verify_destination or _managed_held is None):
        raise ValueError(
            "fresh managed publication requires managed source and checksum verification"
        )
    if _managed_source:
        if sys.platform != "win32":
            raise RuntimeError("managed native source pin requires Windows")
        with ExitStack() as held:
            parent_final = _pin_managed_directory(destination.parent, held)
            return _install_release_native_frontdoor_impl(
                version,
                destination,
                verify_destination=verify_destination,
                _managed_parent=parent_final,
                _fresh_destination=_fresh_destination,
                _managed_held=_managed_held,
            )
    return _install_release_native_frontdoor_impl(
        version,
        destination,
        verify_destination=verify_destination,
        _managed_parent=None,
        _fresh_destination=False,
        _managed_held=None,
    )


def _install_release_native_frontdoor_impl(
    version: str,
    destination: Path,
    *,
    verify_destination: bool,
    _managed_parent: str | None,
    _fresh_destination: bool,
    _managed_held: ExitStack | None,
) -> _NativeFrontdoorInstallResult:
    candidates = _self._native_frontdoor_download_candidates(version)
    if not candidates:
        raise RuntimeError("no release-native front-door asset is available for this platform")

    # Verify the published checksum before executing a downloaded asset.
    try:
        checksums_text = _self._fetch_native_frontdoor_checksums(version)
    except Exception as exc:
        raise RuntimeError(
            "release-native front-door asset install refused: fetching CHECKSUMS.txt for "
            f"v{version} raised {exc}; refusing to install an unverified native binary"
        ) from exc
    if checksums_text is None:
        raise RuntimeError(
            "release-native front-door asset install refused: could not fetch "
            f"CHECKSUMS.txt for v{version}; refusing to install an unverified native binary"
        )

    from tensor_grep.cli.native_download_guard import (
        NativeDownloadCleanupError,
        dispose_guarded,
        hold_asset_identity,
        hold_private_asset,
        publish_fresh_asset,
        read_verified_asset,
    )

    destination.parent.mkdir(parents=True, exist_ok=True)
    download_errors: list[str] = []
    for candidate, url in candidates:
        temp_path = destination.with_name(f"{destination.name}.{uuid4().hex}.tmp")
        guard: int | None = None
        downloaded = False
        temp_cleanup_receipt: tuple[Path, tuple[int, int], tuple[int, int]] | None = None
        publication_attempted = False
        try:
            try:
                candidate_guard = _self._download_native_frontdoor_asset(
                    url, temp_path, retain_guard=True
                )
                if type(candidate_guard) is not int:
                    raise NativeDownloadCleanupError(
                        "native download identity unavailable; temporary may remain"
                    )
                try:
                    os.fstat(candidate_guard)
                except OSError as exc:
                    raise NativeDownloadCleanupError(
                        "native download identity invalid; temporary may remain"
                    ) from exc
                guard = candidate_guard
                if sys.platform != "win32" or os.name != "nt":
                    downloaded = True
                    temp_cleanup_receipt = _capture_owned_native_temporary(temp_path)
            except NativeDownloadCleanupError:
                raise
            except Exception as exc:
                download_errors.append(f"{candidate.flavor} asset unavailable: {exc}")
                continue
            if guard is None:
                raise NativeDownloadCleanupError("native asset identity is unavailable")
            source = (
                hold_private_asset(temp_path, guard, _managed_parent)
                if _managed_parent is not None and guard is not None
                else hold_asset_identity(temp_path, guard)
            )
            with source as pin:
                expected = _self._expected_asset_sha256(checksums_text, candidate.asset_name)
                if expected is None:
                    download_errors.append(
                        f"{candidate.flavor} asset missing checksum for {candidate.asset_name}"
                    )
                    continue
                try:
                    candidate_bytes = read_verified_asset(
                        pin, _self._MAX_NATIVE_ASSET_DOWNLOAD_BYTES, expected
                    )
                except NativeDownloadCleanupError:
                    download_errors.append(f"{candidate.flavor} asset checksum mismatch")
                    continue
                temp_version = _native_tg_version_from_verified_bytes(candidate_bytes, temp_path)
                if not _self._native_tg_version_matches(version, temp_version):
                    download_errors.append(
                        f"{candidate.flavor} asset failed smoke test: downloaded native tg "
                        f"front door reported {temp_version or 'no version'} instead of {version}"
                    )
                    continue
                # Publish only a final read of the held object after its smoke probe.
                candidate_bytes = read_verified_asset(
                    pin, _self._MAX_NATIVE_ASSET_DOWNLOAD_BYTES, expected
                )
                if temp_cleanup_receipt is not None:
                    _verify_owned_native_temporary(temp_path, temp_cleanup_receipt)
            binary_target = _capture_native_publication_target(
                destination,
                max_bytes=_self._MAX_NATIVE_ASSET_DOWNLOAD_BYTES,
                managed_parent=_managed_parent,
            )
            metadata_target = _capture_native_publication_target(
                native_frontdoor_metadata_path(destination),
                max_bytes=_NATIVE_METADATA_MAX_BYTES,
                managed_parent=_managed_parent,
            )
            transaction_targets = [binary_target, metadata_target]
            fresh_hold: ExitStack | None = None
            verification_error: str | None = None
            publication_attempted = True
            try:
                if _fresh_destination:
                    assert _managed_parent is not None and _managed_held is not None
                    fresh_hold = ExitStack()
                    publish_fresh_asset(destination, candidate_bytes, _managed_parent, fresh_hold)
                    published = destination.lstat()
                    binary_target.published_identity = (published.st_dev, published.st_ino)
                    _verify_native_publication_target(binary_target)
                else:
                    install_mode = None if sys.platform.startswith("win") else 0o755
                    _publish_native_publication_target(
                        binary_target,
                        candidate_bytes,
                        mode=install_mode,
                    )
                _verify_native_publication_target(binary_target)
                if verify_destination:
                    installed_bytes = _read_native_publication_target(
                        binary_target,
                        max_bytes=_self._MAX_NATIVE_ASSET_DOWNLOAD_BYTES,
                    )
                    installed_version = _native_tg_version_from_verified_bytes(
                        installed_bytes,
                        destination,
                    )
                    _verify_native_publication_target(binary_target)
                    if not _self._native_tg_version_matches(version, installed_version):
                        verification_error = (
                            f"{candidate.flavor} asset failed install verification: installed native "
                            f"tg front door reported {installed_version or 'no version'} instead of "
                            f"{version}"
                        )
                else:
                    installed_bytes = _read_native_publication_target(
                        binary_target,
                        max_bytes=_self._MAX_NATIVE_ASSET_DOWNLOAD_BYTES,
                    )
                    installed_digest = hashlib.sha256(installed_bytes).hexdigest()
                    if installed_digest != expected:
                        verification_error = (
                            f"{candidate.flavor} asset failed install checksum verification: "
                            f"checksum mismatch for {candidate.asset_name}"
                        )
                if verification_error is not None:
                    if fresh_hold is not None:
                        fresh_hold.close()
                        fresh_hold = None
                    _rollback_native_publication_transaction(
                        transaction_targets,
                        RuntimeError(verification_error),
                    )
                    download_errors.append(verification_error)
                    continue
                _self._write_native_frontdoor_metadata(
                    destination,
                    version=version,
                    candidate=candidate,
                    _transaction_target=metadata_target,
                )
                _verify_native_publication_target(binary_target)
                if metadata_target.published_identity is not None:
                    _verify_native_publication_target(metadata_target)
                if fresh_hold is not None:
                    transferred = fresh_hold.pop_all()
                    try:
                        assert _managed_held is not None
                        _managed_held.callback(transferred.close)
                    except BaseException:
                        transferred.close()
                        raise
            except BaseException as exc:
                if fresh_hold is not None:
                    fresh_hold.close()
                    fresh_hold = None
                _rollback_native_publication_transaction(transaction_targets, exc)
                raise
            finally:
                if fresh_hold is not None:
                    fresh_hold.close()
            requested_flavor = _requested_native_frontdoor_flavor()
            downgrade_reason = _native_frontdoor_downgrade_reason(
                requested_flavor=requested_flavor,
                installed_flavor=candidate.flavor,
                download_errors=download_errors,
            )
            if downgrade_reason is not None:
                typer.echo(
                    f"WARNING: requested native tg front-door flavor '{requested_flavor}' "
                    f"was not installed ({downgrade_reason}); installed '{candidate.flavor}' "
                    "instead. Run 'tg doctor' to check the requested-vs-installed native "
                    "flavor.",
                    err=True,
                )
            return _NativeFrontdoorInstallResult(
                url=url,
                flavor=candidate.flavor,
                asset_name=candidate.asset_name,
                requested_flavor=requested_flavor,
                downgrade_reason=downgrade_reason,
            )
        finally:
            if guard is not None:
                state = (
                    "destination may have changed"
                    if publication_attempted
                    else "before installation"
                )
                active_error = sys.exception()
                if active_error is not None:
                    state += f"; preceding failure: {active_error}"
                elif download_errors:
                    state += f"; preceding failure: {download_errors[-1]}"
                if sys.platform == "win32" and os.name == "nt":
                    dispose_guarded(temp_path, guard, state=state)
                    guard = None
                else:
                    try:
                        os.close(guard)
                    except OSError as exc:
                        raise NativeDownloadCleanupError(
                            f"native download identity close failed {state}: {exc}"
                        ) from exc
                    guard = None
            if downloaded:
                if temp_cleanup_receipt is None:
                    raise NativeDownloadCleanupError(
                        "native download cleanup refused without parent and leaf identities"
                    )
                root, parent_identity, file_identity = temp_cleanup_receipt
                outer_error = sys.exception()
                try:
                    confined.unlink_confined(
                        root,
                        temp_path,
                        expected_parent_identity=parent_identity,
                        expected_file_identity=file_identity,
                    )
                except OSError as exc:
                    prefix = f"{outer_error}; " if outer_error is not None else ""
                    cleanup_error = NativeDownloadCleanupError(
                        prefix + f"native download cleanup failed for its captured temporary: {exc}"
                    )
                    if isinstance(outer_error, BaseExceptionGroup):
                        raise BaseExceptionGroup(
                            outer_error.message,
                            [*outer_error.exceptions, cleanup_error],
                        ) from exc
                    raise cleanup_error from exc

    raise RuntimeError(
        "release-native front-door asset install failed: " + "; ".join(download_errors)
    )


def managed_windows_install_root(executable: str) -> Path | None:
    """Return the managed root after validating its profile, ancestry, and opened handles."""
    from tensor_grep.cli.managed_runtime_activation import managed_windows_install_root

    return managed_windows_install_root(executable)


def selected_managed_windows_version(install_root: Path) -> str | None:
    try:
        from tensor_grep.cli.managed_runtime_reader import read_managed_runtime

        managed = read_managed_runtime(trusted_root=install_root)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"managed runtime selector cannot be trusted: {exc}") from exc
    if managed is None:
        return None
    generation_root = install_root / "runtimes" / managed.selection.generation
    try:
        with ExitStack() as held:
            _pin_managed_directory(install_root, held)
            _pin_managed_directory(install_root / "runtimes", held)
            _pin_managed_directory(generation_root, held)
            _pin_managed_generation_executables(generation_root, held)
    except (OSError, RuntimeError):
        raise RuntimeError(
            "managed runtime selector points to an incomplete or untrusted generation"
        ) from None
    return managed.selection.version


def _pin_managed_directory(path: Path, held: ExitStack) -> str:
    """Retain each directory handle while checking its final path and ACL."""
    from tensor_grep.cli import managed_runtime_reader as reader
    from tensor_grep.cli import session_daemon_trust as trust
    from tensor_grep.cli import session_daemon_winsec as winsec

    if (
        not path.is_absolute()
        or len(path.drive) != 2
        or path.drive[1] != ":"
        or len(path.parts) < 2
    ):
        raise RuntimeError("managed runtime directory must be below a local drive root")
    current = Path(path.anchor)
    drive_handle = winsec.open_no_follow(str(current), directory=True, share=3)
    if drive_handle is None:
        raise RuntimeError("managed runtime drive root is missing or unsafe")
    held.callback(winsec.close_handle, drive_handle)
    parent_final = winsec.final_path(drive_handle)
    if reader._final_key(parent_final) != reader._final_key(str(current)):
        raise RuntimeError("managed runtime drive root identity changed")
    for component in path.parts[1:]:
        current = current / component
        handle = winsec.open_no_follow(str(current), directory=True, share=3)
        if handle is None:
            raise RuntimeError(f"managed runtime directory is missing or unsafe: {current}")
        held.callback(winsec.close_handle, handle)
        final = winsec.final_path(handle)
        if parent_final is not None and not reader._is_direct_child(final, parent_final, component):
            raise RuntimeError("managed runtime directory identity changed during validation")
        if current == path:
            if not trust._windows_integrity_handle_trusted(handle):
                raise RuntimeError("managed runtime directory ACL is not trusted")
        else:
            details = winsec.owner_and_dacl_entries(handle)
            sid = trust._win_current_user_sid()
            if details is None or sid is None or not trust._windows_owner_ok(details[0], sid):
                raise RuntimeError("managed runtime ancestor owner is not trusted")
            if not trust._windows_ancestor_dacl_ok(details[1], sid):
                raise RuntimeError("managed runtime ancestor ACL is not trusted")
        parent_final = final
    if parent_final is None:
        raise RuntimeError("managed runtime directory final path is unavailable")
    return parent_final


def _validate_managed_leaf_handle(handle: int, parent_final: str, name: str) -> None:
    from tensor_grep.cli import managed_runtime_reader as reader
    from tensor_grep.cli import session_daemon_trust as trust
    from tensor_grep.cli import session_daemon_winsec as winsec

    if not trust._windows_integrity_handle_trusted(handle):
        raise RuntimeError(f"managed runtime executable ACL is not trusted: {name}")
    if winsec.link_count(handle) != 1:
        raise RuntimeError(f"managed runtime executable must have one hard link: {name}")
    if not reader._is_direct_child(winsec.final_path(handle), parent_final, name):
        raise RuntimeError(f"managed runtime executable is outside its pinned directory: {name}")


def _pin_managed_executable(path: Path, held: ExitStack) -> None:
    from tensor_grep.cli import session_daemon_winsec as winsec

    parent_final = _pin_managed_directory(path.parent, held)
    handle = winsec.open_no_follow(str(path), share=1)
    if handle is None:
        raise RuntimeError(f"managed runtime executable is missing or unsafe: {path.name}")
    try:
        _validate_managed_leaf_handle(handle, parent_final, path.name)
    except BaseException:
        winsec.close_handle(handle)
        raise
    held.callback(winsec.close_handle, handle)


def _pin_managed_generation_executables(generation_root: Path, held: ExitStack) -> None:
    _pin_managed_directory(generation_root / ".venv", held)
    _pin_managed_executable(generation_root / "bin" / "tg.exe", held)
    _pin_managed_executable(generation_root / ".venv" / "Scripts" / "python.exe", held)


def _validate_managed_publication_descriptor(descriptor: int, parent_final: str, name: str) -> None:
    import msvcrt

    descriptor_handle = msvcrt.get_osfhandle(descriptor)  # type: ignore[attr-defined]
    _validate_managed_leaf_handle(descriptor_handle, parent_final, name)


def _ensure_managed_generation_not_older(install_root: Path, version: str) -> None:
    selected_version = selected_managed_windows_version(install_root)
    if selected_version is not None and _self._is_version_newer(selected_version, version):
        raise RuntimeError(
            f"managed runtime selector advanced to {selected_version}; "
            f"refusing to activate older candidate {version}"
        )


def _publish_managed_generation(
    install_root: Path,
    generation: str,
    version: str,
    held: ExitStack,
    publication_attempted: list[bool] | None = None,
) -> None:
    """Publish one verified generation; the caller holds the selector lock and generation pins."""
    from tensor_grep.cli.managed_runtime_activation import publish_managed_generation

    publish_managed_generation(install_root, generation, version, held, publication_attempted)


def _create_activation_ready_event() -> int:
    from tensor_grep.cli import session_daemon_winsec as winsec

    return winsec.create_inheritable_event()


def _signal_activation_ready(ready_handle: int) -> None:
    from tensor_grep.cli import session_daemon_winsec as winsec

    winsec.signal_event(ready_handle)


class _ManagedActivationUnsettledError(RuntimeError):
    pass


_MANAGED_ACTIVATION_WORKER_MAY_LIVE = "_managed_activation_worker_may_live"


_MANAGED_ACTIVATION_READY_TIMEOUT_MS = 90_000


def _wait_for_managed_activation_ready(kernel: object, handles: object) -> int:
    wait = kernel.WaitForMultipleObjects  # type: ignore[attr-defined]
    return int(wait(2, handles, False, _MANAGED_ACTIVATION_READY_TIMEOUT_MS))


def _schedule_managed_activation(
    candidate_python: Path,
    install_root: Path,
    generation: str,
    expected_version: str,
    parent_handle: int,
    held: ExitStack,
) -> Path:
    """Start an isolated helper and return only after its pinned preflight is ready."""
    from tensor_grep.cli.managed_runtime_activation import schedule_managed_activation

    return schedule_managed_activation(
        candidate_python, install_root, generation, expected_version, parent_handle, held
    )


def _stable_dispatcher_matches_release(version: str, stable_path: Path) -> bool:
    """Keep a launcher only when its bytes match a checksum-listed release asset."""
    from tensor_grep.cli.managed_runtime_activation import stable_dispatcher_matches_release

    return stable_dispatcher_matches_release(version, stable_path)


def _normalize_generation_owner(
    generation_root: Path, stable_path: Path, target_owner: str | None
) -> None:
    from tensor_grep.cli.managed_runtime_activation import normalize_generation_owner

    normalize_generation_owner(generation_root, stable_path, target_owner)


def _activate_managed_generation_after_parent(
    parent_handle: int,
    ready_handle: int,
    install_root: Path,
    generation: str,
    version: str,
) -> int:
    """Wait for the old launcher, repair its stable dispatcher, then publish selection."""
    from tensor_grep.cli.managed_runtime_activation import (
        activate_managed_generation_after_parent,
    )

    return activate_managed_generation_after_parent(
        parent_handle, ready_handle, install_root, generation, version
    )


def stage_managed_windows_runtime(
    executable: str,
    package_spec: str,
    expected_version: str,
    *,
    expected_source_version: str | None = None,
) -> ManagedWindowsRuntimeInstall:
    """Install a verified generation beside the active runtime, then select it."""
    from tensor_grep.cli.managed_runtime_activation import stage_managed_windows_runtime as stage

    return stage(
        executable,
        package_spec,
        expected_version,
        expected_source_version=expected_source_version,
    )


def _pin_stable_launcher_directory(install_root: Path, held: ExitStack) -> Path:
    from tensor_grep.cli.managed_runtime_activation import pin_stable_launcher_directory

    return pin_stable_launcher_directory(install_root, held)


def _windows_managed_native_bin_dir() -> Path | None:
    try:
        install_root = managed_windows_install_root(sys.executable)
    except (AttributeError, OSError, RuntimeError):
        return None
    return install_root / "bin" if install_root is not None else None
