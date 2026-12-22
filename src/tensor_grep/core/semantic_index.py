"""Persisted chunk-BM25 semantic index, kept SEPARATE from the Rust TGI v3 .tg_index.

Layout under the index dir (default ``<root>/.tg_semantic_index/``, overridable via
``TG_SEMANTIC_INDEX_DIR``):
- ``bm25_chunks.json`` -- the chunk corpus ``[{file_path, start_line, end_line, text}, ...]``
- ``bm25_meta.json``   -- ``{fingerprint, file_count, chunk_count, version, files}``

Staleness mirrors (does not duplicate) the Rust index.rs mtime semantics: a fingerprint over the
indexed files' paths + mtimes is stored at build time and re-checked at load; a mismatch warns and
returns ``None`` so the caller falls back to the unranked path rather than serving stale results.

NOTE: this persisted-index acceleration is NOT yet wired into the CLI. The live ``tg search --rank``
path ranks in-memory via :mod:`tensor_grep.core.reranker`; there is intentionally no ``tg index``
command yet. These helpers are the building blocks for a future indexed-acceleration command — the
stderr messages therefore describe the in-memory fallback rather than instructing a command that
does not exist.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from tensor_grep.core.retrieval_bm25 import Bm25Index
from tensor_grep.core.retrieval_chunker import Chunk, chunk_file, current_chunker_mode

# v2 (was 1): folds the active chunker mode (fixed-window vs cAST structural, TG_CHUNKER) into the
# schema so a structural-chunked index can never silently fuse with -- or be silently reused by --
# a stale fixed-window index (or vice versa). See ``load_or_warn``'s version+mode check below and
# ``retrieval_chunker.current_chunker_mode``'s docstring for the bug class this closes.
INDEX_VERSION: int = 2
_CHUNKS_NAME = "bm25_chunks.json"
_META_NAME = "bm25_meta.json"


def default_index_dir(root: str | None = None) -> Path:
    """Resolve the semantic index directory: ``TG_SEMANTIC_INDEX_DIR`` or ``<root>/.tg_semantic_index``."""
    env = os.environ.get("TG_SEMANTIC_INDEX_DIR")
    if env:
        return Path(env)
    base = Path(root) if root else Path.cwd()
    return base / ".tg_semantic_index"


def compute_fingerprint(file_paths: list[str]) -> str:
    """SHA-256 over sorted file paths + their mtimes; missing files hash as a sentinel."""
    digest = hashlib.sha256()
    for path in sorted(file_paths):
        digest.update(path.encode("utf-8", errors="replace"))
        try:
            digest.update(str(os.stat(path).st_mtime_ns).encode("ascii"))
        except OSError:
            digest.update(b"\x00missing")
    return digest.hexdigest()


_MAX_DIGEST_FILE_BYTES = 16 * 1024 * 1024


def _compute_content_digest(
    file_paths: list[str], *, max_bytes: int = _MAX_DIGEST_FILE_BYTES
) -> str:
    """SHA-256 over sorted file paths, byte lengths, and bounded file contents (<= max_bytes)."""
    digest = hashlib.sha256()
    for path in sorted(file_paths):
        digest.update(path.encode("utf-8", errors="replace"))
        digest.update(b"\x00")
        try:
            st = os.stat(path)
            if st.st_size > max_bytes:
                digest.update(f"\x00oversized:{st.st_size}".encode("ascii"))
                continue
            file_digest = hashlib.sha256()
            size = 0
            oversized = False
            with open(path, "rb") as handle:
                while chunk := handle.read(min(65536, max_bytes + 1 - size)):
                    size += len(chunk)
                    if size > max_bytes:
                        oversized = True
                        break
                    file_digest.update(chunk)
            if oversized:
                digest.update(b"\x00oversized")
            else:
                digest.update(f"{size}:".encode("ascii"))
                digest.update(file_digest.digest())
        except OSError:
            digest.update(b"\x00missing")
    return digest.hexdigest()


def build_and_save(
    file_paths: list[str],
    index_dir: Path,
    *,
    chunk_size: int = 30,
    overlap: int = 5,
) -> Bm25Index:
    """Chunk all files, build a :class:`Bm25Index`, and persist it (+ fingerprint) to ``index_dir``."""
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")
    if overlap < 0:
        raise ValueError(f"overlap must be non-negative, got {overlap}")
    before_fingerprint = compute_fingerprint(file_paths)
    before_content = _compute_content_digest(file_paths)
    chunks: list[Chunk] = []
    for path in file_paths:
        chunks.extend(chunk_file(path, chunk_size=chunk_size, overlap=overlap))
    after_fingerprint = compute_fingerprint(file_paths)
    after_content = _compute_content_digest(file_paths)
    if after_fingerprint != before_fingerprint or after_content != before_content:
        raise ValueError(
            "Source files changed during semantic index construction; "
            "refusing to publish stale chunks."
        )
    index = Bm25Index(chunks)

    index_dir.mkdir(parents=True, exist_ok=True)
    chunk_records = [
        {
            "file_path": c.file_path,
            "start_line": c.start_line,
            "end_line": c.end_line,
            "text": c.text,
        }
        for c in chunks
    ]
    chunks_payload = json.dumps(chunk_records).encode("utf-8")
    chunks_sha256 = hashlib.sha256(chunks_payload).hexdigest()
    meta = {
        "fingerprint": after_fingerprint,
        "chunks_sha256": chunks_sha256,
        "file_count": len(file_paths),
        "chunk_count": len(chunks),
        "version": INDEX_VERSION,
        "chunker_mode": current_chunker_mode(),
        "files": sorted(file_paths),
    }
    meta_payload = json.dumps(meta).encode("utf-8")
    chunks_path = index_dir / _CHUNKS_NAME
    meta_path = index_dir / _META_NAME
    chunks_backup_path: Path | None = None
    had_prior_chunks = chunks_path.exists()
    if had_prior_chunks:
        with tempfile.NamedTemporaryFile(
            dir=index_dir, prefix=f".{_CHUNKS_NAME}.", suffix=".bak", delete=False
        ) as bak:
            chunks_backup_path = Path(bak.name)
        try:
            shutil.copyfile(chunks_path, chunks_backup_path)
        except BaseException:
            try:
                chunks_backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    preserve_backup = False
    try:
        _atomic_write_bytes(chunks_path, chunks_payload)
        try:
            _atomic_write_bytes(meta_path, meta_payload)
        except BaseException as meta_err:
            if chunks_backup_path is not None:
                backup_path = chunks_backup_path
                try:
                    os.replace(backup_path, chunks_path)
                    chunks_backup_path = None
                except BaseException as restore_err:
                    preserve_backup = True
                    backup_status = (
                        f"retained backup at {backup_path}"
                        if backup_path.exists()
                        else f"backup missing at {backup_path}"
                    )
                    detail = (
                        f"Metadata write failed ({meta_err!r}) and restoring prior "
                        f"{_CHUNKS_NAME} failed ({restore_err!r}); {backup_status}"
                    )
                    if isinstance(meta_err, Exception) and isinstance(restore_err, OSError):
                        raise OSError(detail) from meta_err
                    try:
                        print(f"[tensor-grep] {detail}", file=sys.stderr)
                    except OSError:
                        pass
                    if isinstance(restore_err, OSError):
                        raise meta_err from restore_err
                    raise
            elif not had_prior_chunks:
                try:
                    chunks_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
    finally:
        if chunks_backup_path is not None and not preserve_backup:
            try:
                chunks_backup_path.unlink(missing_ok=True)
            except OSError:
                pass
    return index


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load_or_warn(index_dir: Path) -> Bm25Index | None:
    """Load the persisted index, or warn to stderr and return ``None`` if missing or stale."""
    chunks_path = index_dir / _CHUNKS_NAME
    meta_path = index_dir / _META_NAME
    if not chunks_path.is_file() or not meta_path.is_file():
        print(
            f"tg: no persisted semantic index at {index_dir}; falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        print(
            f"tg: semantic index metadata at {index_dir} is unreadable or corrupt; "
            "falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None
    if not isinstance(meta, dict):
        print(
            f"tg: semantic index metadata at {index_dir} has invalid shape; "
            "falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None

    if meta.get("version") != INDEX_VERSION:
        print(
            f"tg: semantic index at {index_dir} was built with schema version "
            f"{meta.get('version')!r} (current is {INDEX_VERSION}); falling back to in-memory "
            "ranking.",
            file=sys.stderr,
        )
        return None

    stored_mode = meta.get("chunker_mode")
    active_mode = current_chunker_mode()
    if stored_mode != active_mode:
        print(
            f"tg: semantic index at {index_dir} was built with chunker mode {stored_mode!r} but "
            f"the active mode is {active_mode!r} (TG_CHUNKER); falling back to in-memory ranking "
            "rather than mixing chunk boundaries from two different chunkers.",
            file=sys.stderr,
        )
        return None

    raw_files = meta.get("files", [])
    if not isinstance(raw_files, list) or not all(isinstance(p, str) for p in raw_files):
        print(
            f"tg: semantic index metadata at {index_dir} has invalid files list; "
            "falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None
    current = compute_fingerprint(raw_files)
    if current != meta.get("fingerprint"):
        print(
            f"tg: semantic index at {index_dir} is stale (files changed since indexing); "
            "falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None

    try:
        chunks_bytes = chunks_path.read_bytes()
    except OSError:
        print(
            f"tg: semantic index chunks at {index_dir} are unreadable; "
            "falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None
    expected_sha256 = meta.get("chunks_sha256")
    actual_sha256 = hashlib.sha256(chunks_bytes).hexdigest()
    if not isinstance(expected_sha256, str) or actual_sha256 != expected_sha256:
        print(
            f"tg: semantic index at {index_dir} failed chunk integrity check "
            "(chunks_sha256 mismatch); falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None

    try:
        chunk_records = json.loads(chunks_bytes.decode("utf-8"))
        if not isinstance(chunk_records, list):
            raise ValueError("chunks payload must be a list")
        chunks: list[Chunk] = []
        for r in chunk_records:
            if not isinstance(r, dict):
                raise ValueError("chunk record must be an object")
            file_path = r["file_path"]
            start_line = r["start_line"]
            end_line = r["end_line"]
            text = r["text"]
            if (
                not isinstance(file_path, str)
                or not isinstance(text, str)
                or isinstance(start_line, bool)
                or not isinstance(start_line, int)
                or isinstance(end_line, bool)
                or not isinstance(end_line, int)
            ):
                raise TypeError("chunk record fields have invalid types")
            if start_line < 1 or end_line < start_line:
                raise ValueError("chunk record line range must be 1-based and non-inverted")
            chunks.append(
                Chunk(
                    file_path=file_path,
                    start_line=start_line,
                    end_line=end_line,
                    text=text,
                )
            )
        return Bm25Index(chunks)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, KeyError, TypeError):
        print(
            f"tg: semantic index chunks at {index_dir} are corrupt; "
            "falling back to in-memory ranking.",
            file=sys.stderr,
        )
        return None
