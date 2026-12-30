from __future__ import annotations

import gzip
import hashlib
import inspect
import json
import math
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from uuid import uuid4

from tensor_grep.cli._index_lock import atomic_write_bytes_anchored, index_lock
from tensor_grep.cli.lsp_child_env import confine_child_lookups
from tensor_grep.cli.rustup_proxy import (
    _cargo_bin_dir as _cargo_bin_dir,
)
from tensor_grep.cli.rustup_proxy import (
    _find_alternate_path_rust_analyzer as _find_alternate_path_rust_analyzer,
)
from tensor_grep.cli.rustup_proxy import (
    _is_rustup_proxy_binary as _is_rustup_proxy_binary,
)
from tensor_grep.cli.rustup_proxy import (
    _resolve_rustup_active_toolchain as _resolve_rustup_active_toolchain,
)
from tensor_grep.cli.rustup_proxy import (
    _rustup_proxy_has_component as _rustup_proxy_has_component,
)
from tensor_grep.cli.rustup_proxy import refused_rustup_toolchain, rustup_default_toolchain
from tensor_grep.io.executable_paths import is_file_or_warn, system_executable
from tensor_grep.io.trusted_paths import printable

_MANAGED_PROVIDER_HOME_ENV_VAR = "TENSOR_GREP_LSP_PROVIDER_HOME"
_NODE_VERSION = "22.14.0"
_NODE_PACKAGE_SPECS = (
    "pyright@1.1.409",
    "typescript@6.0.3",
    "typescript-language-server@5.1.3",
    "intelephense@1.18.0",
)

# Pin + verify the managed Node runtime archive (fail-closed). SHA-256 from the official
# nodejs.org SHASUMS256.txt for v{_NODE_VERSION}, keyed by the exact archive filename
# _node_archive_name() requests (Linux .tar.xz, macOS .tar.gz, Windows .zip). Update this table
# together with _NODE_VERSION; a CI test asserts no entry is empty.
_NODE_SHA256: dict[str, str] = {
    f"node-v{_NODE_VERSION}-win-x64.zip": (
        "55b639295920b219bb2acbcfa00f90393a2789095b7323f79475c9f34795f217"
    ),
    f"node-v{_NODE_VERSION}-linux-x64.tar.xz": (
        "69b09dba5c8dcb05c4e4273a4340db1005abeafe3927efda2bc5b249e80437ec"
    ),
    f"node-v{_NODE_VERSION}-linux-arm64.tar.xz": (
        "08bfbf538bad0e8cbb0269f0173cca28d705874a67a22f60b57d99dc99e30050"
    ),
    f"node-v{_NODE_VERSION}-darwin-x64.tar.gz": (
        "6698587713ab565a94a360e091df9f6d91c8fadda6d00f0cf6526e9b40bed250"
    ),
    f"node-v{_NODE_VERSION}-darwin-arm64.tar.gz": (
        "e9404633bc02a5162c5c573b1e2490f5fb44648345d64a958b17e325729a5e42"
    ),
}

# Cap toolchain downloads so a malicious/oversized response can't exhaust memory or disk before
# the checksum is verified (mirrors the native front-door + npm install posture).
_MAX_TOOLCHAIN_DOWNLOAD_BYTES = 256 * 1024 * 1024
_MAX_TOOLCHAIN_EXTRACTED_BYTES = 1024 * 1024 * 1024

# audit S5: pin rust-analyzer to an exact release + verify each artifact's SHA-256 (fail-closed).
# Hashes are the sha256 of the downloaded release asset (the .gz on Unix, the .zip on Windows) for
# this tag, taken from https://github.com/rust-lang/rust-analyzer/releases/tag/2025-01-13. Update
# _RUST_ANALYZER_VERSION and these hashes together; a CI test asserts none is empty.
_RUST_ANALYZER_VERSION = "2025-01-13"
_RUST_ANALYZER_SHA256: dict[str, str] = {
    # platform_key -> sha256 of the downloaded artifact (.zip on Windows, .gz elsewhere)
    "windows/x86_64": "61188792c6d9aea497c0de071b5df28bb31a265b99796c2ca314ca4541605dab",
    "linux/x86_64": "c0583d4f57b14f001d74ff187d9c266e0ebe9b07a8d8ba3ac3dd4a658f780707",
    "linux/arm64": "e6e69ec26dc079df5e8431db851806fe0d5da9b9f17d115ad5d527004878e3d6",
    "darwin/x86_64": "490c66314989b37f795e41ada5f59f182e13aa762d0c6b527041e5e3b8f4cc1d",
    "darwin/arm64": "8092463bff864116b52b4c6c9153a24f7d41659dfc3c8485130430341f534d28",
}

# Pin gopls + csharp-ls to exact versions instead of "latest"/unversioned. Once the version is
# pinned, integrity is enforced fail-closed by each ecosystem's checksum DB: Go's GOSUMDB
# (sum.golang.org) for `go install gopls@vX`, and NuGet package signing for the dotnet tool.
_GOPLS_VERSION = "v0.22.0"
_CSHARP_LS_VERSION = "0.25.0"

_LANGUAGE_ALIASES = {
    "python": "python",
    "javascript": "javascript",
    "js": "javascript",
    "typescript": "typescript",
    "ts": "typescript",
    "go": "go",
    "golang": "go",
    "rust": "rust",
    "java": "java",
    "c": "c",
    "cpp": "cpp",
    "c++": "cpp",
    "csharp": "csharp",
    "c#": "csharp",
    "cs": "csharp",
    "php": "php",
    "kotlin": "kotlin",
    "swift": "swift",
    "lua": "lua",
}

_LANGUAGE_ORDER = [
    "python",
    "javascript",
    "typescript",
    "go",
    "rust",
    "java",
    "c",
    "cpp",
    "csharp",
    "php",
    "kotlin",
    "swift",
    "lua",
]


def managed_provider_root(root_override: Path | None = None) -> Path:
    if root_override is not None:
        return Path(os.path.realpath(os.path.expanduser(str(root_override))))
    configured = os.environ.get(_MANAGED_PROVIDER_HOME_ENV_VAR)
    if configured:
        return Path(os.path.realpath(os.path.expanduser(configured)))
    return Path(
        os.path.realpath(os.path.join(os.path.expanduser("~"), ".tensor-grep", "providers"))
    )


def supported_lsp_languages() -> list[str]:
    return list(_LANGUAGE_ORDER)


def canonical_language(language: str) -> str:
    normalized = language.lower().strip()
    return _LANGUAGE_ALIASES.get(normalized, normalized)


def is_windows() -> bool:
    return sys_platform().startswith("win")


def sys_platform() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    return platform.system().lower()


def _normalized_machine() -> str:
    machine = platform.machine().lower()
    if machine in {"amd64", "x86_64"}:
        return "x86_64"
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    return machine


def _node_runtime_dir(root: Path) -> Path:
    return root / "node-runtime"


def _node_packages_dir(root: Path) -> Path:
    return root / "node-packages"


def _managed_bin_dir(root: Path) -> Path:
    return root / "bin"


def _node_executable(root: Path) -> Path:
    runtime_dir = _node_runtime_dir(root)
    if is_windows():
        return runtime_dir / "node.exe"
    return runtime_dir / "bin" / "node"


def _node_runtime_path_entry(root: Path) -> Path:
    if is_windows():
        return _node_runtime_dir(root)
    return _node_runtime_dir(root) / "bin"


def _npm_executable(root: Path) -> Path:
    runtime_dir = _node_runtime_dir(root)
    if is_windows():
        return runtime_dir / "npm.cmd"
    return runtime_dir / "bin" / "npm"


def _managed_node_binary(root: Path, binary_name: str) -> Path:
    suffix = ".cmd" if is_windows() else ""
    return _node_packages_dir(root) / "node_modules" / ".bin" / f"{binary_name}{suffix}"


def _managed_bin_binary(root: Path, binary_name: str) -> Path:
    suffix = ".exe" if is_windows() else ""
    return _managed_bin_dir(root) / f"{binary_name}{suffix}"


def _provider_args(binary: str, language: str) -> list[str]:
    normalized = canonical_language(language)
    if normalized in {"python", "javascript", "typescript", "php"}:
        return [binary, "--stdio"]
    return [binary]


def _node_archive_name() -> str:
    system = sys_platform()
    machine = _normalized_machine()
    if system == "windows" and machine == "x86_64":
        return f"node-v{_NODE_VERSION}-win-x64.zip"
    if system == "linux" and machine == "x86_64":
        return f"node-v{_NODE_VERSION}-linux-x64.tar.xz"
    if system == "linux" and machine == "arm64":
        return f"node-v{_NODE_VERSION}-linux-arm64.tar.xz"
    if system == "darwin" and machine == "x86_64":
        return f"node-v{_NODE_VERSION}-darwin-x64.tar.gz"
    if system == "darwin" and machine == "arm64":
        return f"node-v{_NODE_VERSION}-darwin-arm64.tar.gz"
    raise RuntimeError(f"Unsupported platform for managed Node runtime: {system}/{machine}")


_STDLIB_URLOPEN = urllib.request.urlopen


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if urllib.parse.urlparse(newurl).scheme.lower() != "https":
            raise ValueError(f"Refusing non-HTTPS toolchain redirect URL: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str, destination: Path) -> None:
    if urllib.parse.urlparse(url).scheme.lower() != "https":
        raise ValueError(f"Refusing non-HTTPS toolchain download URL: {url}")
    raw_deadline = os.environ.get("TG_LSP_DOWNLOAD_DEADLINE_S", "300")
    try:
        deadline_s = float(raw_deadline)
    except (TypeError, ValueError):
        deadline_s = 300.0
    if not math.isfinite(deadline_s):
        deadline_s = 300.0
    # Stream through one held descriptor. Windows claims DESTINATION directly and deletes by
    # opened-object identity on failure. POSIX writes inside a private anchored staging directory
    # and hard-links the completed file into place, so a failed transfer never needs a racy
    # stat-then-unlink of the public destination name.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    parent_fd: int | None = None
    staging_fd: int | None = None
    staging_name: str | None = None
    staging_leaf = "payload"
    raw_fd = -1
    owned: os.stat_result | None = None
    failure: BaseException | None = None
    try:
        if is_windows():
            raw_fd = os.open(destination, flags, 0o644)
        else:
            parent_fd = os.open(
                destination.parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            candidate_staging = f".tg-download-{uuid4().hex}"
            os.mkdir(candidate_staging, 0o700, dir_fd=parent_fd)
            staging_name = candidate_staging
            staging_fd = os.open(
                staging_name,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
            raw_fd = os.open(staging_leaf, flags, 0o600, dir_fd=staging_fd)
        owned = os.fstat(raw_fd)
        total = 0
        start = time.monotonic()
        if deadline_s <= 0:
            raise RuntimeError(
                f"Toolchain download exceeded {deadline_s}s total download deadline: {url}"
            )
        request_timeout = min(60.0, deadline_s)
        if urllib.request.urlopen is _STDLIB_URLOPEN:
            opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
            response_cm = opener.open(url, timeout=request_timeout)
        else:
            response_cm = urllib.request.urlopen(url, timeout=request_timeout)
        with response_cm as response:
            final_url = response.geturl() if hasattr(response, "geturl") else url
            if (
                isinstance(final_url, str)
                and final_url
                and urllib.parse.urlparse(final_url).scheme.lower() != "https"
            ):
                raise ValueError(f"Refusing non-HTTPS toolchain redirect URL: {final_url}")
            # Keep descriptor ownership here so failure cleanup can validate the opened object.
            with os.fdopen(raw_fd, "wb", closefd=False) as output:
                while True:
                    if time.monotonic() - start > deadline_s:
                        raise RuntimeError(
                            f"Toolchain download exceeded {deadline_s}s total download deadline: "
                            f"{url}"
                        )
                    chunk = response.read(65536)
                    elapsed = time.monotonic() - start
                    if elapsed > deadline_s:
                        raise RuntimeError(
                            f"Toolchain download exceeded {deadline_s}s total download deadline: "
                            f"{url}"
                        )
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_TOOLCHAIN_DOWNLOAD_BYTES:
                        raise RuntimeError(
                            f"Toolchain download exceeded {_MAX_TOOLCHAIN_DOWNLOAD_BYTES} bytes "
                            f"(possible oversized or malicious response): {url}"
                        )
                    output.write(chunk)
        if staging_fd is not None:
            assert parent_fd is not None
            os.link(
                staging_leaf,
                destination.name,
                src_dir_fd=staging_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
    except BaseException as error:
        failure = error
        if is_windows() and owned is not None:
            # Windows can only reopen/delete the exact identity after releasing this writer.
            try:
                os.close(raw_fd)
            except OSError as cleanup_error:
                error.add_note(f"Failed to close partial download: {cleanup_error}")
            else:
                raw_fd = -1
                try:
                    from tensor_grep.io.windows_publication import unlink_open

                    unlink_open(destination, (owned.st_dev, owned.st_ino))
                except OSError as cleanup_error:
                    error.add_note(f"Failed to remove owned partial download: {cleanup_error}")
        raise
    finally:
        close_errors: list[OSError] = []
        if raw_fd >= 0:
            try:
                os.close(raw_fd)
            except OSError as exc:
                close_errors.append(exc)
        if staging_fd is not None:
            try:
                os.unlink(staging_leaf, dir_fd=staging_fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                close_errors.append(exc)
            try:
                os.close(staging_fd)
            except OSError as exc:
                close_errors.append(exc)
        if parent_fd is not None and staging_name is not None:
            try:
                os.rmdir(staging_name, dir_fd=parent_fd)
            except OSError as exc:
                close_errors.append(exc)
        if parent_fd is not None:
            try:
                os.close(parent_fd)
            except OSError as exc:
                close_errors.append(exc)
        if close_errors:
            if failure is not None:
                for item in close_errors:
                    failure.add_note(f"Failed to close partial download handle: {item}")
            else:
                for item in close_errors[1:]:
                    close_errors[0].add_note(f"Additional close failure: {item}")
                raise close_errors[0]


def _allow_unverified_toolchain() -> bool:
    """Explicit opt-out for air-gapped/offline installs: TG_ALLOW_UNVERIFIED_TOOLCHAIN=1 skips
    integrity verification (fail-OPEN by consent). The default posture is fail-CLOSED."""
    return os.environ.get("TG_ALLOW_UNVERIFIED_TOOLCHAIN", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_node_archive(archive_path: Path, archive_name: str) -> None:
    """Fail-closed: verify the downloaded Node archive against its pinned SHA-256 BEFORE extraction.

    Refuses (raises) when no pinned hash exists or the hash mismatches, unless the explicit
    TG_ALLOW_UNVERIFIED_TOOLCHAIN opt-out is set.
    """
    if _allow_unverified_toolchain():
        import warnings

        warnings.warn(
            f"TG_ALLOW_UNVERIFIED_TOOLCHAIN set; skipping checksum verification of {archive_name}",
            stacklevel=2,
        )
        return
    expected = _NODE_SHA256.get(archive_name, "")
    if not expected:
        raise RuntimeError(
            f"No pinned SHA-256 for Node archive {archive_name}; refusing to install an unverified "
            "runtime (set TG_ALLOW_UNVERIFIED_TOOLCHAIN=1 to override)."
        )
    actual = _sha256_file(archive_path)
    if actual.lower() != expected.lower():
        raise RuntimeError(
            f"Node archive {archive_name} failed checksum verification (expected {expected}, "
            f"got {actual}); refusing to install a tampered runtime."
        )


def _safe_extract_tar(archive: tarfile.TarFile, destination: Path) -> None:
    # audit S6: validate member names AND symlink/hardlink targets; reject members
    # that would resolve outside the destination tree (CVE-2007-4559 class).
    destination_root = destination.resolve()
    members = archive.getmembers()
    member_sizes: dict[Path, int] = {}
    link_targets: dict[Path, Path] = {}
    total_extracted_bytes = 0
    for member in members:
        if member.size < 0:
            raise RuntimeError(f"Archive member has invalid negative size: {member.name}")
        target = (destination / member.name).resolve()
        if target != destination_root and destination_root not in target.parents:
            raise RuntimeError(f"Archive member escapes destination: {member.name}")
        total_extracted_bytes += member.size
        if member.isfile():
            member_sizes[target] = member.size
        if member.issym() or member.islnk():
            if target == destination_root:
                raise RuntimeError(f"Archive member link overwrites destination: {member.name}")
            link_target = member.linkname
            if (
                not link_target
                or Path(link_target).is_absolute()
                or link_target.startswith(("/", "\\"))
            ):
                raise RuntimeError(
                    f"Archive member symlink/hardlink escapes destination: "
                    f"{member.name} -> {link_target}"
                )
            if member.issym():
                link_base = (destination / member.name).parent
            else:
                link_base = destination_root
            resolved_link = (link_base / link_target).resolve()
            if (
                resolved_link != destination_root and destination_root not in resolved_link.parents
            ) or (member.islnk() and resolved_link == destination_root):
                raise RuntimeError(
                    f"Archive member symlink/hardlink escapes destination: "
                    f"{member.name} -> {link_target}"
                )
            link_targets[target] = resolved_link
    for resolved_link in link_targets.values():
        cursor = resolved_link
        seen: set[Path] = set()
        while cursor in link_targets and cursor not in seen and len(seen) < 16:
            seen.add(cursor)
            cursor = link_targets[cursor]
        total_extracted_bytes += member_sizes.get(cursor, 0)
    if total_extracted_bytes > _MAX_TOOLCHAIN_EXTRACTED_BYTES:
        raise RuntimeError(f"Archive extracted size exceeds {_MAX_TOOLCHAIN_EXTRACTED_BYTES} bytes")
    # Use filter='data' on Python 3.12+ to apply additional hardening; fall back
    # to our pre-validated extractall on older releases.
    try:
        archive.extractall(destination, filter="data")  # type: ignore[call-arg]
    except TypeError:
        # Python < 3.12 does not support the filter= parameter; our manual
        # validation above already guards against path-traversal attacks.
        archive.extractall(destination)


def _safe_extract_zip(archive: zipfile.ZipFile, destination: Path) -> None:
    destination_root = destination.resolve()
    total_extracted_bytes = 0
    for info in archive.infolist():
        target = (destination / info.filename).resolve()
        if target != destination_root and destination_root not in target.parents:
            raise RuntimeError(f"Archive member escapes destination: {info.filename}")
        if info.file_size < 0:
            raise RuntimeError(f"Archive member has invalid negative size: {info.filename}")
        total_extracted_bytes += info.file_size
        if total_extracted_bytes > _MAX_TOOLCHAIN_EXTRACTED_BYTES:
            raise RuntimeError(
                f"Archive extracted size exceeds {_MAX_TOOLCHAIN_EXTRACTED_BYTES} bytes"
            )
    archive.extractall(destination)


def _extract_archive(archive_path: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    if archive_path.suffix == ".zip":
        with zipfile.ZipFile(archive_path) as archive:
            _safe_extract_zip(archive, destination)
    else:
        with tarfile.open(archive_path) as archive:
            _safe_extract_tar(archive, destination)
    extracted_children = [child for child in destination.iterdir() if child.is_dir()]
    if len(extracted_children) != 1:
        raise RuntimeError(f"Expected one extracted directory from {archive_path.name}")
    return extracted_children[0]


def _remove_stale_staging_path(path: Path) -> None:
    """Remove a leftover staging/backup path, INCLUDING when it is a symlink.

    `shutil.rmtree` REFUSES a symlink, and `ignore_errors=True` makes that refusal silent, so the
    previous `if path.exists(): shutil.rmtree(path, ignore_errors=True)` was a no-op against
    exactly the input it most needed to clear. The subsequent `shutil.move(extracted, staged_dir)`
    then follows the surviving link and writes the downloaded runtime INTO the link target.

    Measured before this fix, not theorised: rmtree left the link in place, and the move deposited
    the payload inside the target directory alongside an untouched canary file.

    `exists()` also follows symlinks and returns False for a DANGLING one, so the old guard could
    skip a broken link that `move` would still happily resolve against. Test `is_symlink()` first
    and unlink unconditionally.
    """
    # UNLINK FIRST, rmtree only as the fallback. Order is load-bearing and is NOT arbitrary:
    #   * `is_dir()` FOLLOWS links, so testing it first would route a directory symlink into
    #     rmtree and reintroduce the very bug this function exists to fix.
    #   * `is_symlink()` is FALSE for a Windows directory JUNCTION while `is_dir()` is True, and
    #     `shutil.rmtree` refuses junctions exactly as it refuses symlinks. An is_symlink()-first
    #     fix therefore still lets a junction survive -- measured on Windows: junction survived,
    #     and the following shutil.move deposited the payload in the junction target. Any
    #     unprivileged user can create a junction (a symlink needs SeCreateSymbolicLinkPrivilege),
    #     so the junction case is the MORE reachable one, not the exotic one.
    # `unlink()` succeeds on a symlink, a junction, and a plain file, and removes the LINK rather
    # than recursing into its target. A real directory raises, which is the fallback signal.
    try:
        path.unlink()
        return
    except FileNotFoundError:
        return
    except OSError:
        # a real directory (PermissionError on Windows, IsADirectoryError on POSIX)
        pass
    shutil.rmtree(path, ignore_errors=True)


def _ensure_node_runtime(root: Path) -> Path:
    runtime_dir = _node_runtime_dir(root)
    node_executable = _node_executable(root)
    if node_executable.is_file():
        return runtime_dir

    archive_name = _node_archive_name()
    url = f"https://nodejs.org/dist/v{_NODE_VERSION}/{archive_name}"
    runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    with index_lock(root / ".node-runtime.lock", timeout_s=300.0):
        if node_executable.is_file():
            return runtime_dir
        # Stage the new runtime NEXT TO runtime_dir (same filesystem -> atomic rename), and BACK UP
        # the existing runtime instead of deleting it up front. A download/extract/move failure must
        # never brick a previously-working provider runtime (audit): on any failure the backup is
        # restored.
        staged_dir = runtime_dir.with_name(f".{runtime_dir.name}.staging-{os.getpid()}")
        backup_dir = runtime_dir.with_name(f".{runtime_dir.name}.backup-{os.getpid()}")
        for stale in (staged_dir, backup_dir):
            _remove_stale_staging_path(stale)
        with tempfile.TemporaryDirectory(prefix="tg-node-") as temp_dir_raw:
            temp_dir = Path(temp_dir_raw)
            archive_path = temp_dir / archive_name
            _download(url, archive_path)
            _verify_node_archive(archive_path, archive_name)
            extracted_dir = _extract_archive(archive_path, temp_dir / "extract")
            shutil.move(
                str(extracted_dir), str(staged_dir)
            )  # into place (cross-fs copy) before any swap
        had_previous = runtime_dir.exists()
        if had_previous:
            os.replace(
                str(runtime_dir), str(backup_dir)
            )  # atomic move-aside, not a destructive delete
        try:
            os.replace(str(staged_dir), str(runtime_dir))  # atomic swap-in (same filesystem)
            if not node_executable.is_file():
                raise RuntimeError(
                    f"Managed Node runtime install failed: missing {node_executable}"
                )
        except Exception:
            # Restore the previous working runtime on any failure of the swap/verify.
            _remove_stale_staging_path(runtime_dir)
            if had_previous:
                os.replace(str(backup_dir), str(runtime_dir))
            raise
        if had_previous:
            _remove_stale_staging_path(backup_dir)
        return runtime_dir


def _write_package_json(root: Path) -> None:
    package_dir = _node_packages_dir(root)
    package_dir.mkdir(parents=True, exist_ok=True)
    package_json = package_dir / "package.json"
    if package_json.exists():
        return
    package_json.write_text(
        json.dumps({"name": "tensor-grep-lsp-providers", "private": True}, indent=2),
        encoding="utf-8",
    )


def wrap_windows_batch_command(command: list[str]) -> list[str]:
    """Route a ``.cmd``/``.bat`` shim through ``cmd.exe`` on Windows.

    Windows ``CreateProcess`` cannot launch a batch script directly — ``subprocess`` raises
    ``WinError 193`` ("%1 is not a valid Win32 application"). The managed Node toolchain ships
    every entry point as a ``.cmd`` shim (``npm.cmd``, ``pyright-langserver.cmd``,
    ``intelephense.cmd``, ``typescript-language-server.cmd``), so every managed-LSP spawn hits
    this. No-op on non-Windows and for real executables. The test suite mocks ``subprocess``,
    so CI never exercised the real launch — this is the fix for that blind spot.
    """
    if command and is_windows() and Path(command[0]).suffix.lower() in {".cmd", ".bat"}:
        return [system_executable("cmd.exe"), "/C", *command]
    return command


# Managed Node LSP shim name -> npm package name. NOT 1:1: pyright-langserver ships in
# the `pyright` package. Used to resolve the trusted JS entrypoint for the CWE-427 bypass.
_MANAGED_NODE_BIN_TO_PACKAGE = {
    "pyright-langserver": "pyright",
    "typescript-language-server": "typescript-language-server",
    "intelephense": "intelephense",
}


def managed_provider_js_entrypoint(binary_name: str, root: Path) -> Path:
    """Resolve a managed Node LSP shim to its trusted absolute JS entrypoint.

    Reads the package's ``package.json['bin']`` (the stable contract) rather than
    text-parsing the generated ``.cmd`` cmd-shim (npm's cmd-shim template drifts across
    versions with no stability guarantee). Fails CLOSED — raises on any resolution gap —
    so the caller can never silently fall back to the CWD-searchable ``cmd.exe``/``.cmd``
    launch path (CWE-427).
    """
    package = _MANAGED_NODE_BIN_TO_PACKAGE.get(binary_name)
    if package is None:
        raise ValueError(f"no managed npm package known for LSP shim {binary_name!r}")
    package_dir = _node_packages_dir(root) / "node_modules" / package
    data = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
    bin_field = data.get("bin")
    relative: str | None
    if isinstance(bin_field, str):
        relative = bin_field
    elif isinstance(bin_field, dict):
        relative = bin_field.get(binary_name)
    else:
        relative = None
    if not isinstance(relative, str) or not relative:
        raise ValueError(f"package.json for {package!r} has no bin entry for {binary_name!r}")
    package_root = package_dir.resolve()
    entry = (package_dir / relative).resolve()
    if not entry.is_relative_to(package_root):
        raise ValueError(
            f"package.json bin entry for {package!r} ({binary_name!r}) escapes package directory: "
            f"{relative!r}"
        )
    if not entry.is_file():
        raise FileNotFoundError(f"managed LSP entrypoint missing: {entry}")
    return entry


def direct_managed_node_command(command: list[str], *, root: Path) -> list[str] | None:
    """Rewrite a MANAGED Node ``.cmd`` shim spawn into a direct, trusted-absolute
    ``[node.exe, entry.js, *args]`` argv, bypassing the CWE-427-vulnerable cmd-shim.

    The npm ``.cmd`` shim resolves a BARE ``node`` token, which ``cmd.exe`` searches
    CWD-first — and for an LSP spawn CWD is the attacker-controlled analyzed workspace, so
    a planted ``workspace_root\\node.exe`` hijacks the language server. Rewriting to the
    trusted absolute node runtime + JS entrypoint removes every CWD-searchable name.

    Returns ``None`` (caller keeps its existing ``wrap_windows_batch_command`` path) for
    every case this bypass must NOT touch: non-Windows, non-managed/external providers, and
    managed native ``.exe`` binaries (rust-analyzer/gopls/csharp-ls). Once the gate passes
    (a managed Windows ``.cmd``/``.bat`` shim), any failure to resolve the trusted node
    runtime or JS entrypoint RAISES (fail closed) — it never returns ``None``, so it can
    never silently drop back to the vulnerable shim.
    """
    if not command or not is_windows():
        return None
    if _command_source(command, root) != "managed":
        return None
    if Path(command[0]).suffix.lower() not in {".cmd", ".bat"}:
        return None
    node_exe = _node_executable(root)
    if not node_exe.is_file():
        raise FileNotFoundError(f"managed node runtime missing: {node_exe}")
    js_entry = managed_provider_js_entrypoint(Path(command[0]).stem, root)
    return [str(node_exe), str(js_entry), *command[1:]]


def _run_checked(command: list[str], *, cwd: Path | None = None) -> None:
    command = wrap_windows_batch_command(command)
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd is not None else None,
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Command timed out after 300s: {' '.join(command)}") from exc
    if completed.returncode == 0:
        return
    raise RuntimeError(
        f"Command failed ({completed.returncode}): {' '.join(command)}\n"
        f"stdout: {completed.stdout}\nstderr: {completed.stderr}"
    )


def _ensure_node_packages(root: Path) -> None:
    required_binaries = [
        _managed_node_binary(root, "pyright-langserver"),
        _managed_node_binary(root, "typescript-language-server"),
        _managed_node_binary(root, "intelephense"),
    ]
    if all(binary.is_file() for binary in required_binaries):
        return
    _ensure_node_runtime(root)
    _write_package_json(root)
    _run_checked(
        [
            str(_npm_executable(root)),
            "install",
            "--no-fund",
            "--no-audit",
            # --ignore-scripts blocks dependency lifecycle scripts (pre/postinstall) AND node-gyp
            # binding.gyp execution — the #1 npm code-exec vector (the 2026 node-gyp worm). The
            # managed providers (pyright / typescript-language-server / intelephense) are pure JS
            # with no native build step, so disabling scripts is safe and needs no selective rebuild.
            "--ignore-scripts",
            *list(_NODE_PACKAGE_SPECS),
        ],
        cwd=_node_packages_dir(root),
    )
    if not all(binary.is_file() for binary in required_binaries):
        raise RuntimeError("Managed Node package install completed without expected LSP binaries")


def _mark_executable(path: Path) -> None:
    current_mode = path.stat().st_mode
    path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _rust_analyzer_artifact_name() -> tuple[str, str]:
    """Return (artifact_filename, platform_key) for the current OS/arch."""
    system = sys_platform()
    machine = _normalized_machine()
    if system == "windows" and machine == "x86_64":
        # Windows ships a .zip (containing rust-analyzer.exe), not a .gz like the Unix targets.
        return "rust-analyzer-x86_64-pc-windows-msvc.zip", "windows/x86_64"
    if system == "linux" and machine == "x86_64":
        return "rust-analyzer-x86_64-unknown-linux-gnu.gz", "linux/x86_64"
    if system == "linux" and machine == "arm64":
        return "rust-analyzer-aarch64-unknown-linux-gnu.gz", "linux/arm64"
    if system == "darwin" and machine == "x86_64":
        return "rust-analyzer-x86_64-apple-darwin.gz", "darwin/x86_64"
    if system == "darwin" and machine == "arm64":
        return "rust-analyzer-aarch64-apple-darwin.gz", "darwin/arm64"
    raise RuntimeError(f"Unsupported platform for rust-analyzer: {system}/{machine}")


def _rust_analyzer_download_url() -> str:
    # audit S5: use a pinned tag instead of "latest" to prevent MITM/supply-chain
    # attacks that redirect the installer to a different binary via tag mutation.
    artifact, _ = _rust_analyzer_artifact_name()
    return (
        f"https://github.com/rust-lang/rust-analyzer/releases/download/"
        f"{_RUST_ANALYZER_VERSION}/{artifact}"
    )


def _verify_rust_analyzer_checksum(archive_path: Path) -> None:
    """Fail-closed: verify SHA-256 of the downloaded rust-analyzer archive BEFORE decompressing
    (audit S5). Raises on a missing pin or a checksum mismatch, unless the explicit
    TG_ALLOW_UNVERIFIED_TOOLCHAIN opt-out is set.
    """
    if _allow_unverified_toolchain():
        import warnings

        warnings.warn(
            "TG_ALLOW_UNVERIFIED_TOOLCHAIN set; skipping rust-analyzer checksum verification",
            stacklevel=2,
        )
        return
    _, platform_key = _rust_analyzer_artifact_name()
    expected = _RUST_ANALYZER_SHA256.get(platform_key, "")
    if not expected:
        raise RuntimeError(
            f"No pinned SHA-256 for rust-analyzer {platform_key}; refusing to install an "
            "unverified binary (set TG_ALLOW_UNVERIFIED_TOOLCHAIN=1 to override)."
        )
    digest = _sha256_file(archive_path)
    if digest.lower() != expected.lower():
        raise RuntimeError(
            f"rust-analyzer archive checksum mismatch for {platform_key}: "
            f"expected {expected}, got {digest}"
        )


def _copy_binary_to_managed(binary: str, destination: Path) -> Path:
    # H2 (#859 class ratchet): `destination` is the fixed, predictable managed-provider install
    # path (`_managed_bin_binary(root, ...)`), not a randomized temp name -- a real pre-planted-
    # symlink target, unlike the checkpoint_store snapshot copies (which pass
    # `follow_symlinks=False` and are exempted for that reason). Plain `shutil.copy2` follows a
    # destination symlink. Route through the anchored helper instead.
    destination.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes_anchored(destination, Path(binary).read_bytes())
    if not is_windows():
        _mark_executable(destination)
    return destination


def _copy_rust_analyzer_from_rustup(destination: Path) -> bool:
    rustup = shutil.which("rustup")
    if not rustup:
        return False
    _run_checked([rustup, "component", "add", "rust-analyzer", "rust-src"])
    binary = shutil.which("rust-analyzer")
    if binary is None:
        cargo_bin = Path.home() / ".cargo" / "bin" / destination.name
        if cargo_bin.is_file():
            binary = str(cargo_bin)
    if binary is None:
        return False
    _copy_binary_to_managed(binary, destination)
    return True


def _extract_rust_analyzer_exe_from_zip(archive_path: Path, destination: Path) -> None:
    # Windows rust-analyzer ships as a .zip with rust-analyzer.exe (+ a .pdb we ignore). Extract
    # ONLY the single top-level .exe member, matched by basename (never a path with separators),
    # so a malicious zip cannot traverse outside the destination.
    with zipfile.ZipFile(archive_path) as bundle:
        exe_members = [
            name
            for name in bundle.namelist()
            if name.lower().endswith(".exe") and "/" not in name and "\\" not in name
        ]
        if not exe_members:
            raise RuntimeError(f"rust-analyzer archive {archive_path.name} has no .exe member")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # H2 (#859 class ratchet): `destination` is the fixed managed rust-analyzer.exe path.
        # The archive is already checksum-verified (`_verify_rust_analyzer_checksum`, called by
        # this function's one caller) before this member is extracted, so the payload is trusted
        # -- the gap was the raw `Path.open("wb")` following a pre-planted destination symlink.
        # Route through the anchored helper instead of streaming to a plain reopen.
        with bundle.open(exe_members[0]) as source:
            data = source.read()
        atomic_write_bytes_anchored(destination, data)


def _download_rust_analyzer(destination: Path) -> None:
    artifact, _ = _rust_analyzer_artifact_name()
    url = _rust_analyzer_download_url()
    with tempfile.TemporaryDirectory(prefix="tg-rust-analyzer-") as temp_dir_raw:
        temp_dir = Path(temp_dir_raw)
        archive_path = temp_dir / artifact
        _download(url, archive_path)
        # audit S5: verify checksum before decompressing/executing the binary.
        _verify_rust_analyzer_checksum(archive_path)
        if artifact.endswith(".zip"):
            _extract_rust_analyzer_exe_from_zip(archive_path, destination)
        else:
            # H2 (#859 class ratchet): same fix as _extract_rust_analyzer_exe_from_zip above --
            # the archive is already checksum-verified at this point, so decompress fully and
            # publish through the anchored helper instead of streaming to a plain reopen of the
            # fixed `destination` path.
            with gzip.open(archive_path, "rb") as compressed:
                data = compressed.read()
            destination.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes_anchored(destination, data)
    if not is_windows():
        _mark_executable(destination)


def _ensure_rust_analyzer(root: Path) -> Path:
    destination = _managed_bin_binary(root, "rust-analyzer")
    if destination.is_file():
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Default to tg's own pinned, checksum-verified download. Only trust the user's rustup/PATH
    # rust-analyzer under the explicit unsafe opt-in: `_copy_rust_analyzer_from_rustup` resolves the
    # binary via `shutil.which`, which a shadowed/stale rust-analyzer on PATH could hijack into
    # becoming the "managed" provider, bypassing the pin.
    if not (_allow_unverified_toolchain() and _copy_rust_analyzer_from_rustup(destination)):
        _download_rust_analyzer(destination)
    if not destination.is_file():
        raise RuntimeError(f"Managed rust-analyzer install failed: missing {destination}")
    return destination


def _find_go_binary_name(root: Path, binary_name: str) -> Path | None:
    go = shutil.which("go")
    if not go:
        return None
    for env_name in ("GOBIN", "GOPATH"):
        try:
            completed = subprocess.run(
                [go, "env", env_name],
                stdin=subprocess.DEVNULL,
                check=False,
                capture_output=True,
                text=False,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        except subprocess.TimeoutExpired:
            return None
        value = os.fsdecode(completed.stdout or b"").removesuffix("\n")
        if not value:
            continue
        parent = Path(value) if env_name == "GOBIN" else Path(value) / "bin"
        candidate = parent / _managed_bin_binary(root, binary_name).name
        if candidate.is_file():
            return candidate
    return None


def _ensure_gopls(root: Path) -> Path:
    destination = _managed_bin_binary(root, "gopls")
    if destination.is_file():
        return destination
    # Only accept a pre-existing PATH binary under the explicit unsafe opt-in: otherwise a stale or
    # shadowed `gopls` on PATH would silently become the "managed" provider, bypassing the version
    # pin. By default, install the pinned (GOSUMDB-verified) version below.
    existing = shutil.which("gopls")
    if existing and _allow_unverified_toolchain():
        return _copy_binary_to_managed(existing, destination)
    go = shutil.which("go")
    if not go:
        raise RuntimeError("Go toolchain not found; unable to install gopls")
    _run_checked([go, "install", f"golang.org/x/tools/gopls@{_GOPLS_VERSION}"])
    built = _find_go_binary_name(root, "gopls")
    if built is None:
        raise RuntimeError("Go install completed without a discoverable gopls binary")
    return _copy_binary_to_managed(str(built), destination)


def _ensure_csharp_ls(root: Path) -> Path:
    destination = _managed_bin_binary(root, "csharp-ls")
    if destination.is_file():
        return destination
    # Only accept a pre-existing PATH binary under the explicit unsafe opt-in (see _ensure_gopls):
    # by default install the pinned, NuGet-verified version below.
    existing = shutil.which("csharp-ls")
    if existing and _allow_unverified_toolchain():
        return _copy_binary_to_managed(existing, destination)
    dotnet = shutil.which("dotnet")
    if not dotnet:
        raise RuntimeError("dotnet not found; unable to install csharp-ls")
    tool_dir = _managed_bin_dir(root)
    tool_dir.mkdir(parents=True, exist_ok=True)
    install_cmd = [
        dotnet,
        "tool",
        "install",
        "--tool-path",
        str(tool_dir),
        "--version",
        _CSHARP_LS_VERSION,
        "csharp-ls",
    ]
    try:
        completed = subprocess.run(
            install_cmd,
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("dotnet tool install csharp-ls timed out after 300s") from exc
    if completed.returncode != 0:
        if "already installed" in completed.stderr.lower():
            # A different version may already be on the tool-path; converge it to the pinned
            # version rather than silently accepting whatever happens to be installed.
            _run_checked([
                dotnet,
                "tool",
                "update",
                "--tool-path",
                str(tool_dir),
                "--version",
                _CSHARP_LS_VERSION,
                "csharp-ls",
            ])
        else:
            raise RuntimeError(f"dotnet tool install csharp-ls failed: {completed.stderr.strip()}")
    if not destination.is_file():
        raise RuntimeError(f"dotnet tool install completed without {destination.name}")
    return destination


def _accepts_kwarg(func: Any, name: str) -> bool:
    params = inspect.signature(func).parameters.values()
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def _find_on_path(candidates: list[str], workspace_root: Path | None = None) -> str | None:
    from tensor_grep.cli.apply_policy import resolve_program

    for candidate in candidates:
        resolved = resolve_program(candidate, workspace_root)[0]
        if resolved:
            return resolved
    return None


PROVIDER_BINARY_BY_LANGUAGE = {
    "python": "pyright-langserver",
    "javascript": "typescript-language-server",
    "typescript": "typescript-language-server",
    "go": "gopls",
    "rust": "rust-analyzer",
    "java": "jdtls",
    "c": "clangd",
    "cpp": "clangd",
    "csharp": "csharp-ls",
    "php": "intelephense",
    "kotlin": "kotlin-lsp",
    "swift": "sourcekit-lsp",
    "lua": "lua-language-server",
}


def ignored_provider_notices(language: str, workspace_root: Path | None = None) -> list[str]:
    """What was passed over while looking for the server, and why."""
    from tensor_grep.cli.apply_policy import resolve_program

    name = PROVIDER_BINARY_BY_LANGUAGE[language]
    cargo_bin = os.path.abspath(_cargo_bin_dir()) if name == "rust-analyzer" else None
    notice = resolve_program(name, workspace_root, extra_directory=cargo_bin)[1]
    notices = [notice] if notice else []
    if name == "rust-analyzer" and (refused := refused_rustup_toolchain(workspace_root)):
        file, why = printable(str(refused[0])), printable(refused[1])
        notices.append(f"ignored the toolchain named by {file}: {why}")
    return notices


def binary_not_found_message(language: str, workspace_root: Path | None = None) -> str:
    """The "not found" error text, naming anything passed over."""
    notices = ignored_provider_notices(language, workspace_root)
    return "; ".join([
        f"{PROVIDER_BINARY_BY_LANGUAGE[language]} binary not found or not readable",
        *notices,
    ])


def _swift_command(workspace_root: Path | None = None) -> list[str] | None:
    resolved = _find_on_path(["sourcekit-lsp"], workspace_root)
    if resolved:
        return [resolved]
    if sys_platform() != "darwin":
        return None
    xcrun = _find_on_path(["xcrun"], workspace_root)
    if not xcrun:
        return None
    try:
        completed = subprocess.run(
            [xcrun, "--find", "sourcekit-lsp"],
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            text=False,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        return None
    candidate = os.fsdecode(completed.stdout or b"").removesuffix("\n")
    if completed.returncode == 0 and candidate:
        return [candidate]
    return None


def managed_provider_command(
    language: str, *, managed_root: Path | None = None
) -> list[str] | None:
    root = managed_provider_root(managed_root)
    normalized = canonical_language(language)
    if normalized == "python":
        binary = _managed_node_binary(root, "pyright-langserver")
    elif normalized in {"javascript", "typescript"}:
        binary = _managed_node_binary(root, "typescript-language-server")
    elif normalized == "php":
        binary = _managed_node_binary(root, "intelephense")
    elif normalized == "rust":
        binary = _managed_bin_binary(root, "rust-analyzer")
    elif normalized == "go":
        binary = _managed_bin_binary(root, "gopls")
    elif normalized == "csharp":
        binary = _managed_bin_binary(root, "csharp-ls")
    else:
        return None
    if not is_file_or_warn(binary, _MANAGED_PROVIDER_HOME_ENV_VAR):
        return None
    return _provider_args(str(binary.resolve()), normalized)


def path_provider_command(language: str, *, workspace_root: Path | None = None) -> list[str] | None:
    normalized = canonical_language(language)
    if normalized == "python":
        resolved = _find_on_path(["pyright-langserver"], workspace_root)
    elif normalized in {"javascript", "typescript"}:
        resolved = _find_on_path(["typescript-language-server"], workspace_root)
    elif normalized == "go":
        resolved = _find_on_path(["gopls"], workspace_root)
    elif normalized == "rust":
        resolved = _resolve_rust_path_binary(workspace_root=workspace_root)
    elif normalized == "java":
        resolved = _find_on_path(["jdtls"], workspace_root)
    elif normalized in {"c", "cpp"}:
        resolved = _find_on_path(["clangd"], workspace_root)
    elif normalized == "csharp":
        resolved = _find_on_path(["csharp-ls"], workspace_root)
    elif normalized == "php":
        resolved = _find_on_path(["intelephense"], workspace_root)
    elif normalized == "kotlin":
        resolved = _find_on_path(["kotlin-lsp"], workspace_root)
    elif normalized == "swift":
        return _swift_command(workspace_root)
    elif normalized == "lua":
        resolved = _find_on_path(["lua-language-server", "lua-language-server.exe"], workspace_root)
    else:
        return None
    if not resolved:
        return None
    return _provider_args(resolved, normalized)


def resolved_provider_command(
    language: str,
    *,
    managed_root: Path | None = None,
    workspace_root: Path | None = None,
) -> list[str] | None:
    command, _, _ = _resolve_provider_state(
        language, managed_root=managed_root, workspace_root=workspace_root
    )
    return command


_DEFAULT_RESOLVED_PROVIDER_COMMAND = resolved_provider_command


def managed_provider_env(
    command: list[str],
    *,
    base_env: dict[str, str] | None = None,
    managed_root: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, str]:
    """The environment for a language server, managed or found on PATH."""
    env = dict(os.environ if base_env is None else base_env)
    confine_child_lookups(env, workspace_root)
    if refused_rustup_toolchain(workspace_root) is not None:
        # A server that runs cargo or rustc would reach the same toolchain file.
        env["RUSTUP_TOOLCHAIN"] = rustup_default_toolchain()
    root = managed_provider_root(managed_root)
    if _command_source(command, root) != "managed":
        return env
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        env.pop(key, None)
    path_entries = [str(_node_runtime_path_entry(root)), str(_managed_bin_dir(root).resolve())]
    existing_path = env.get("PATH")
    if existing_path:
        path_entries.append(existing_path)
    env["PATH"] = os.pathsep.join(path_entries)
    return env


def _command_source(command: list[str] | None, root: Path) -> str:
    if not command:
        return "missing"
    try:
        command_path = Path(command[0]).resolve()
        command_path.relative_to(root)
    except ValueError:
        return "path"
    except OSError:
        return "path"
    return "managed"


def install_managed_lsp_providers(
    *,
    python_executable: str,
    managed_root: Path | None = None,
    include_toolchain_providers: bool = False,
) -> dict[str, Any]:
    root = managed_provider_root(managed_root)
    root.mkdir(parents=True, exist_ok=True)

    errors: dict[str, str] = {}
    try:
        _ensure_node_packages(root)
    except Exception as exc:
        errors["node"] = str(exc)
    if include_toolchain_providers:
        try:
            _ensure_rust_analyzer(root)
        except Exception as exc:
            errors["rust"] = str(exc)
    toolchain_installers = (("go", _ensure_gopls), ("csharp", _ensure_csharp_ls))
    for language, installer in toolchain_installers if include_toolchain_providers else ():
        try:
            installer(root)
        except Exception as exc:
            errors[language] = str(exc)

    providers: dict[str, dict[str, Any]] = {}
    for language in supported_lsp_languages():
        inspection = inspect_provider_command(language, managed_root=root)
        command = inspection["command"]
        install_error = errors.get(language)
        if language in {"python", "javascript", "typescript", "php"}:
            install_error = install_error or errors.get("node")
        entry: dict[str, Any] = {
            "command": command,
            "available": inspection["available"],
            "command_source": inspection["command_source"],
            "install_error": install_error,
        }
        if inspection.get("remediation") is not None:
            entry["remediation"] = inspection["remediation"]
        providers[language] = entry

    payload: dict[str, Any] = {
        "python_executable": python_executable,
        "managed_provider_root": str(root),
        "include_toolchain_providers": include_toolchain_providers,
        "node": {
            "runtime": str(_node_executable(root)),
            "packages_dir": str(_node_packages_dir(root)),
            "package_specs": list(_NODE_PACKAGE_SPECS),
            "installed": not bool(errors.get("node")),
        },
        "providers": providers,
        "summary": _build_lsp_setup_summary(providers),
    }
    if errors:
        payload["install_errors"] = errors
    return payload


_TOOLCHAIN_OPT_IN_LANGUAGES = ("rust", "go", "csharp")
_EXTERNAL_SDK_LANGUAGES = ("kotlin", "swift")
_PARSER_BACKED_LANGUAGES = frozenset({
    "python",
    "javascript",
    "typescript",
    "rust",
    "go",
    "java",
    "php",
    "csharp",
    "c",
    "cpp",
})


def fallback_mode_label(
    missing_languages: Iterable[str],
    *,
    resolution_gaps: Iterable[dict[str, Any]] | None = None,
) -> str:
    """Return an honest fallback label for *missing_languages*."""
    from tensor_grep.cli.lang_registry import LANGUAGE_REGISTRY

    parser_backed = (
        frozenset(LANGUAGE_REGISTRY.keys()) if LANGUAGE_REGISTRY else _PARSER_BACKED_LANGUAGES
    )
    non_parser_from_gaps: set[str] = set()
    if resolution_gaps is not None:
        for gap in resolution_gaps:
            if not isinstance(gap, dict):
                continue
            reason = str(gap.get("reason") or "")
            if "no registered language extractor" in reason.lower():
                gap_lang = gap.get("language")
                if gap_lang:
                    non_parser_from_gaps.add(canonical_language(str(gap_lang)))

    langs = [canonical_language(str(lang)) for lang in missing_languages]
    if not langs:
        return "text/regex fallback"
    parser_backed_count = sum(
        1 for lang in langs if lang in parser_backed and lang not in non_parser_from_gaps
    )
    if parser_backed_count == len(langs):
        return "tree-sitter fallback"
    if parser_backed_count == 0:
        return "text/regex fallback"
    return "tree-sitter/text fallback"


def _build_lsp_setup_summary(providers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    supported = supported_lsp_languages()
    available_languages = [
        lang for lang in supported if providers.get(lang, {}).get("available") is True
    ]
    missing_languages = [lang for lang in supported if lang not in available_languages]
    toolchain_opt_in_languages = [
        lang for lang in _TOOLCHAIN_OPT_IN_LANGUAGES if lang in missing_languages
    ]
    external_sdk_languages = [lang for lang in _EXTERNAL_SDK_LANGUAGES if lang in missing_languages]
    if toolchain_opt_in_languages:
        fallback_label = f"{fallback_mode_label(missing_languages)} active"
        next_step_hint: str | None = (
            "Optional toolchain LSPs not installed "
            f"({', '.join(toolchain_opt_in_languages)}; {fallback_label}). "
            "Run 'tg lsp-setup --include-toolchain-providers' or 'tg doctor --with-lsp'."
        )
    elif missing_languages:
        fallback_label = f"{fallback_mode_label(missing_languages)} active"
        next_step_hint = (
            "Optional external LSPs not installed "
            f"({', '.join(missing_languages)}; {fallback_label}). "
            "Run 'tg doctor --with-lsp' to inspect."
        )
    else:
        next_step_hint = None
    return {
        "available_count": len(available_languages),
        "total_count": len(supported),
        "available_languages": available_languages,
        "missing_languages": missing_languages,
        "toolchain_opt_in_languages": toolchain_opt_in_languages,
        "external_sdk_languages": external_sdk_languages,
        "next_step_hint": next_step_hint,
    }


_RUSTUP_PROXY_REMEDIATION = (
    "Run 'rustup component add rust-analyzer' or 'tg lsp-setup --include-toolchain-providers'."
)


def _resolve_rust_path_command(
    workspace_root: Path | None = None,
) -> tuple[list[str] | None, bool]:
    from tensor_grep.cli.rustup_proxy import _resolve_rust_analyzer_path_state

    resolved, broken_proxy = _resolve_rust_analyzer_path_state(workspace_root=workspace_root)
    if resolved is None:
        return None, broken_proxy
    return _provider_args(resolved, "rust"), False


def _resolve_rust_path_binary(*, workspace_root: Path | None = None) -> str | None:
    command, _ = _resolve_rust_path_command(workspace_root=workspace_root)
    return command[0] if command else None


def _resolve_provider_state(
    language: str,
    *,
    managed_root: Path | None = None,
    workspace_root: Path | None = None,
) -> tuple[list[str] | None, str, str | None]:
    normalized = canonical_language(language)
    managed = managed_provider_command(normalized, managed_root=managed_root)
    if managed is not None:
        return managed, "managed", None
    if normalized == "rust":
        command, broken_proxy = _resolve_rust_path_command(workspace_root=workspace_root)
        if command is not None:
            return command, "path", None
        if broken_proxy:
            return None, "rustup_proxy_missing_component", _RUSTUP_PROXY_REMEDIATION
        return None, "missing", None
    command = path_provider_command(normalized, workspace_root=workspace_root)
    if command is not None:
        return command, "path", None
    return None, "missing", None


def inspect_provider_command(
    language: str,
    *,
    managed_root: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    normalized = canonical_language(language)
    if resolved_provider_command is _DEFAULT_RESOLVED_PROVIDER_COMMAND:
        command, command_source, remediation = _resolve_provider_state(
            normalized, managed_root=managed_root, workspace_root=workspace_root
        )
        return {
            "command": command,
            "available": command is not None,
            "command_source": command_source,
            "remediation": remediation,
        }
    root = managed_provider_root(managed_root)
    if _accepts_kwarg(resolved_provider_command, "workspace_root"):
        command = resolved_provider_command(
            normalized, managed_root=managed_root, workspace_root=workspace_root
        )
    else:
        command = resolved_provider_command(normalized, managed_root=managed_root)
    if command is not None:
        return {
            "command": command,
            "available": True,
            "command_source": _command_source(command, root),
            "remediation": None,
        }
    if normalized == "rust":
        _, broken_proxy = _resolve_rust_path_command(workspace_root=workspace_root)
        if broken_proxy:
            return {
                "command": None,
                "available": False,
                "command_source": "rustup_proxy_missing_component",
                "remediation": _RUSTUP_PROXY_REMEDIATION,
            }
    return {
        "command": None,
        "available": False,
        "command_source": "missing",
        "remediation": None,
    }
