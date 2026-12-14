"""Bounded verification of the generated files recorded by a codemap stamp."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from tensor_grep.cli.codemap_pinned import PinnedDirectory
from tensor_grep.cli.diff_impact_git import BlobOverCap, PathChanged, UnreadablePath

MAX_STAMP_BYTES = 16 * 1024 * 1024
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_PAGES = 50_000
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_PAGE_NAME = re.compile(r"[A-Za-z0-9_.-]+\.md\Z")


class CodemapOutputError(ValueError):
    """Expected codemap destination or verification-limit refusal."""


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def add_size(text: str, total: int) -> int:
    size = len(text.encode("utf-8"))
    if size > MAX_ARTIFACT_BYTES or total + size > MAX_TOTAL_BYTES:
        raise CodemapOutputError("codemap output exceeds verification byte limits")
    return total + size


def read_stamp(out_dir: PinnedDirectory, name: str) -> bytes | None:
    try:
        return out_dir.read(name, MAX_STAMP_BYTES)
    except (OSError, PathChanged, UnreadablePath, BlobOverCap, ValueError):
        return None


def verify(
    coverage: dict[str, Any],
    out_dir: Path,
    index_path: Path,
    output: PinnedDirectory,
    index_parent: PinnedDirectory,
) -> bool:
    manifest = coverage.get("artifact_manifest")
    if not isinstance(manifest, dict) or set(manifest) != {"version", "index", "pages"}:
        return False
    if type(manifest["version"]) is not int or manifest["version"] != 1:
        return False
    index = manifest["index"]
    pages = manifest["pages"]
    if not isinstance(index, dict) or set(index) != {"path", "sha256"}:
        return False
    if index["path"] != str(index_path) or not isinstance(index["sha256"], str):
        return False
    if not _DIGEST.fullmatch(index["sha256"]):
        return False
    count = coverage.get("folders_total")
    if (
        not isinstance(pages, dict)
        or type(count) is not int
        or count != len(pages)
        or len(pages) > MAX_PAGES
    ):
        return False
    names: set[str] = set()
    for name, sha in pages.items():
        if not isinstance(name, str) or not _PAGE_NAME.fullmatch(name) or name in {".", ".."}:
            return False
        if not isinstance(sha, str) or not _DIGEST.fullmatch(sha) or name.casefold() in names:
            return False
        names.add(name.casefold())
    if index_path.parent == out_dir and index_path.name.casefold() in names:
        return False
    remaining = MAX_TOTAL_BYTES
    try:
        for root, name, sha in [
            (index_parent, index_path.name, index["sha256"]),
            *[(output, name, sha) for name, sha in pages.items()],
        ]:
            data = root.read(name, min(MAX_ARTIFACT_BYTES, remaining))
            remaining -= len(data)
            if hashlib.sha256(data).hexdigest() != sha:
                return False
    except (OSError, PathChanged, UnreadablePath, BlobOverCap, ValueError):
        return False
    return True


def load_and_verify_stamp(
    out_dir: Path,
    index_path: Path,
    publication: Any,
    *,
    coverage_filename: str = "_coverage.json",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    raw_bytes = read_stamp(publication.output, coverage_filename)
    coverage_path = out_dir / coverage_filename
    if raw_bytes is None:
        if not os.path.lexists(coverage_path):
            return None, {
                "fresh": False,
                "reason": f"{coverage_filename} missing at {coverage_path}",
            }
        return None, {
            "fresh": False,
            "reason": (
                f"{coverage_filename} unreadable, symlinked, or exceeds size limit at "
                f"{coverage_path}"
            ),
        }
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None, {"fresh": False, "reason": f"{coverage_filename} is not valid UTF-8"}
    try:
        coverage = json.loads(raw_text)
    except json.JSONDecodeError:
        return None, {"fresh": False, "reason": f"{coverage_filename} is not valid JSON"}
    if not isinstance(coverage, dict):
        return None, {"fresh": False, "reason": f"{coverage_filename} is not a JSON object"}
    if coverage.get("partial"):
        return None, {
            "fresh": False,
            "reason": "map was written partial (truncated at generation)",
        }
    if not verify(coverage, out_dir, index_path, publication.output, publication.index_parent):
        return None, {
            "fresh": False,
            "reason": "codemap generated artifacts are missing, modified, or unverifiable",
        }
    return coverage, None


def normalize_ignore_filters(ignore: Sequence[str] | None) -> list[str]:
    """Strip, drop empty entries, and deduplicate ignore globs in order."""
    seen: set[str] = set()
    normalized: list[str] = []
    for item in ignore or ():
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return normalized


def verify_freshness(
    coverage: dict[str, Any],
    *,
    max_repo_files: int,
    get_live_revision: Callable[[], dict[str, Any]],
    get_live_manifest: Callable[[int, tuple[str, ...]], str],
) -> tuple[str | None, dict[str, Any] | None]:
    if "ignore" not in coverage:
        return None, {
            "fresh": False,
            "reason": "no generation ignore filters recorded (unverifiable)",
        }
    stamped_ignore = coverage["ignore"]
    if (
        not isinstance(stamped_ignore, list)
        or not all(isinstance(item, str) for item in stamped_ignore)
        or normalize_ignore_filters(stamped_ignore) != stamped_ignore
    ):
        return None, {
            "fresh": False,
            "reason": "invalid generation ignore filters recorded (unverifiable)",
        }

    stamped_revision = coverage.get("revision")
    if isinstance(stamped_revision, dict) and stamped_revision.get("status") == "present":
        live_revision = get_live_revision()
        if live_revision.get("status") == "present":
            keys = ("commit_sha", "dirty", "dirty_tree_sha256")
            if all(live_revision.get(k) == stamped_revision.get(k) for k in keys):
                return "git revision identity matches", None
            return None, {
                "fresh": False,
                "reason": "git revision identity changed since generation",
            }

    stamped_manifest = coverage.get("tree_manifest_sha256")
    if not isinstance(stamped_manifest, str) or not stamped_manifest:
        return None, {"fresh": False, "reason": "no tree manifest hash recorded (unverifiable)"}

    stamped_cap = coverage.get("max_repo_files")
    walk_cap = int(stamped_cap) if type(stamped_cap) is int and stamped_cap > 0 else max_repo_files
    try:
        live_manifest = get_live_manifest(walk_cap, tuple(stamped_ignore))
    except OSError:
        return None, {
            "fresh": False,
            "reason": "could not re-walk the tree to verify (unverifiable)",
        }

    if live_manifest == stamped_manifest:
        return "tree manifest matches", None
    return None, {"fresh": False, "reason": "tree manifest changed since generation"}
