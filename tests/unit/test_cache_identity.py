import hashlib
import io
import os
from pathlib import Path

import pytest

from tensor_grep.backends.cache_identity import (
    _CONTENT_FINGERPRINT_CHUNK_BYTES,
    content_fingerprint,
    write_persisted_search_cache,
)


class _RecordingStream(io.BytesIO):
    def __init__(self, payload: bytes):
        super().__init__(payload)
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)


def test_content_fingerprint_is_complete_and_memory_bounded() -> None:
    payload = b"a" * (_CONTENT_FINGERPRINT_CHUNK_BYTES + 17)
    stream = _RecordingStream(payload)

    actual = content_fingerprint(stream)

    assert actual == hashlib.sha256(payload).hexdigest()
    assert len(stream.read_sizes) >= 2
    assert set(stream.read_sizes) == {_CONTENT_FINGERPRINT_CHUNK_BYTES}


def test_backend_cache_keys_never_resolve_search_path(tmp_path, monkeypatch) -> None:
    from tensor_grep.backends.cpu_backend import CPUBackend
    from tensor_grep.backends.stringzilla_backend import StringZillaBackend

    source = tmp_path / "source.log"
    source.write_text("needle\n", encoding="utf-8")
    monkeypatch.setenv("TENSOR_GREP_CPU_REGEX_INDEX_DIR", str(tmp_path / "cpu-cache"))
    monkeypatch.setenv("TENSOR_GREP_STRING_INDEX_DIR", str(tmp_path / "sz-cache"))

    def refuse_resolve(*_args, **_kwargs):
        raise AssertionError("cache key followed a caller-controlled path")

    monkeypatch.setattr(Path, "resolve", refuse_resolve)
    assert CPUBackend._get_prefilter_cache_path(str(source), False).name.endswith("-v3.json")
    assert (
        StringZillaBackend()
        ._get_index_cache_path(str(source), False, False)
        .name.endswith("-v3.json")
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC reparse control")
def test_backend_cache_key_refuses_unc_parent_without_resolving(tmp_path, monkeypatch) -> None:
    from tensor_grep.backends.cpu_backend import CPUBackend
    from tensor_grep.backends.stringzilla_backend import StringZillaBackend

    linked_parent = tmp_path / "network-parent"
    try:
        linked_parent.symlink_to(
            r"\\127.0.0.1\tensor-grep-definitely-missing-share",
            target_is_directory=True,
        )
    except OSError as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")

    def refuse_resolve(*_args, **_kwargs):
        raise AssertionError("cache key attempted resolve-based UNC traversal")

    monkeypatch.setattr(Path, "resolve", refuse_resolve)
    target = str(linked_parent / "source.log")
    with pytest.raises(OSError):
        CPUBackend._get_prefilter_cache_path(target, False)
    with pytest.raises(OSError):
        StringZillaBackend()._get_index_cache_path(target, False, False)


@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_persisted_search_cache_never_mutates_linked_victim(tmp_path, link_kind: str) -> None:
    victim = tmp_path / "victim.json"
    victim.write_bytes(b"DO NOT MODIFY")
    cache = tmp_path / "cache" / "entry.json"
    cache.parent.mkdir()
    try:
        if link_kind == "symlink":
            cache.symlink_to(victim)
        else:
            os.link(victim, cache)
    except OSError as exc:
        pytest.skip(f"{link_kind} unavailable: {exc}")

    assert write_persisted_search_cache(cache, b'{"safe":true}') is False
    assert victim.read_bytes() == b"DO NOT MODIFY"
    if link_kind == "symlink":
        assert cache.is_symlink()
    else:
        assert cache.stat().st_nlink == 2


@pytest.mark.parametrize("backend_name", ["cpu", "stringzilla"])
@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_backend_cache_persistence_refuses_linked_leaf(
    tmp_path, monkeypatch, backend_name: str, link_kind: str
) -> None:
    from tensor_grep.backends.cpu_backend import CPUBackend
    from tensor_grep.backends.stringzilla_backend import StringZillaBackend

    source = tmp_path / "source.log"
    source.write_text("needle here\n", encoding="utf-8")
    if backend_name == "cpu":
        backend = CPUBackend()
        monkeypatch.setenv("TENSOR_GREP_CPU_REGEX_INDEX_DIR", str(tmp_path / "cache"))
        signature = backend._build_file_signature(str(source))
        cache = backend._get_prefilter_cache_path(str(source), False, signature)
    else:
        backend = StringZillaBackend()
        monkeypatch.setenv("TENSOR_GREP_STRING_INDEX_DIR", str(tmp_path / "cache"))
        signature = backend._build_file_signature(str(source))
        cache = backend._get_index_cache_path(str(source), False, False, signature)
    cache.parent.mkdir()
    victim = tmp_path / "victim.json"
    victim.write_bytes(b"DO NOT MODIFY")
    try:
        if link_kind == "symlink":
            cache.symlink_to(victim)
        else:
            os.link(victim, cache)
    except OSError as exc:
        pytest.skip(f"{link_kind} unavailable: {exc}")

    if backend_name == "cpu":
        backend._store_literal_index(
            str(source), False, ["needle here"], {"nee": [0]}, signature[-1]
        )
    else:
        backend._persist_index(
            str(source), False, False, ["needle here"], {"nee": [0]}, signature[-1]
        )

    assert victim.read_bytes() == b"DO NOT MODIFY"


def test_persisted_search_cache_creates_and_replaces(tmp_path) -> None:
    cache = tmp_path / "cache" / "entry.json"
    assert write_persisted_search_cache(cache, b"first")
    assert cache.read_bytes() == b"first"
    assert write_persisted_search_cache(cache, b"second")
    assert cache.read_bytes() == b"second"
