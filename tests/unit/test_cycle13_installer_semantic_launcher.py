from __future__ import annotations

import os
import stat
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tensor_grep.cli import agent_installer, windows_launcher
from tensor_grep.cli import main as cli_main
from tensor_grep.core import retrieval_chunker, semantic_index


def test_codex_install_ignores_mcp_servers_inside_multiline_literal_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.toml"
    original = "developer_instructions = '''\nmcp_servers = { demo = { command = \"foo\" } }\n'''\n"
    cfg.write_text(original, encoding="utf-8")
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "tg")

    changed = agent_installer._update_toml_codex(cfg, add_entry=True, home_dir=tmp_path)

    assert changed is True
    content = cfg.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    assert 'mcp_servers = { demo = { command = "foo" } }' in parsed["developer_instructions"]
    assert parsed["mcp_servers"]["tensor_grep"] == {"command": "tg", "args": ["mcp"]}


def test_codex_install_ignores_mcp_servers_inside_multiline_basic_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.toml"
    original = 'developer_instructions = """\nmcp_servers = { demo = { command = "foo" } }\n"""\n'
    cfg.write_text(original, encoding="utf-8")
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "tg")

    changed = agent_installer._update_toml_codex(cfg, add_entry=True, home_dir=tmp_path)

    assert changed is True
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert 'mcp_servers = { demo = { command = "foo" } }' in parsed["developer_instructions"]
    assert parsed["mcp_servers"]["tensor_grep"] == {"command": "tg", "args": ["mcp"]}


def test_codex_install_refuses_write_when_tensor_grep_entry_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.toml"
    original = 'mcp_servers = { demo = { command = "foo" } }\n'
    cfg.write_text(original, encoding="utf-8")
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "tg")
    monkeypatch.setattr(
        agent_installer,
        "_rewrite_inline_mcp_servers_line",
        lambda line, insert_entry=None: line.replace("foo", "bar"),
    )

    with pytest.raises(ValueError, match="does not contain \\[mcp_servers\\.tensor_grep\\]"):
        agent_installer._update_toml_codex(cfg, add_entry=True, home_dir=tmp_path)

    assert cfg.read_text(encoding="utf-8") == original


def test_semantic_index_build_rejects_mid_build_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "sample.py"
    src.write_text("alpha = 1\n", encoding="utf-8")
    index_dir = tmp_path / "idx"
    real_chunk_file = semantic_index.chunk_file

    def _mutate_after_chunk(path: str, *, chunk_size: int = 30, overlap: int = 5):
        chunks = real_chunk_file(path, chunk_size=chunk_size, overlap=overlap)
        target = Path(path)
        prev_ns = os.stat(target).st_mtime_ns
        target.write_text("beta = 2\n", encoding="utf-8")
        os.utime(target, ns=(prev_ns + 1_000_000, prev_ns + 1_000_000))
        return chunks

    monkeypatch.setattr(semantic_index, "chunk_file", _mutate_after_chunk)

    with pytest.raises(ValueError, match="changed during semantic index construction"):
        semantic_index.build_and_save([str(src)], index_dir)

    assert not (index_dir / "bm25_chunks.json").exists()
    assert not (index_dir / "bm25_meta.json").exists()


def test_semantic_index_build_rejects_mid_build_content_change_with_preserved_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "sample.py"
    src.write_text("alpha = 1\n", encoding="utf-8")
    preserved_ns = os.stat(src).st_mtime_ns
    index_dir = tmp_path / "idx"
    real_chunk_file = semantic_index.chunk_file

    def _mutate_content_keep_mtime(path: str, *, chunk_size: int = 30, overlap: int = 5):
        chunks = real_chunk_file(path, chunk_size=chunk_size, overlap=overlap)
        target = Path(path)
        target.write_text("gamma = 9\n", encoding="utf-8")
        os.utime(target, ns=(preserved_ns, preserved_ns))
        return chunks

    monkeypatch.setattr(semantic_index, "chunk_file", _mutate_content_keep_mtime)

    with pytest.raises(ValueError, match="changed during semantic index construction"):
        semantic_index.build_and_save([str(src)], index_dir)

    assert not (index_dir / "bm25_chunks.json").exists()
    assert not (index_dir / "bm25_meta.json").exists()


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (FileNotFoundError("missing"), True),
        (NotADirectoryError("not a dir"), True),
        (PermissionError("denied"), False),
    ],
)
def test_windows_fixed_dir_lacks_tg_exe_distinguishes_missing_from_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: OSError,
    expected: bool,
) -> None:
    missing_dir = tmp_path / "parent" / "child"
    candidate = missing_dir / "tg.exe"
    target_parent = str(tmp_path / "parent")

    real_lstat = os.lstat

    def _fake_lstat(path: str | os.PathLike[str]):
        if str(path) == target_parent:
            raise exc
        return real_lstat(path)

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    assert windows_launcher._windows_fixed_dir_lacks_tg_exe(missing_dir, candidate) is expected


def test_windows_fixed_dir_lacks_tg_exe_keeps_reparse_ancestor_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "junction" / "missing-child"
    candidate = directory / "tg.exe"
    junction_path = str(tmp_path / "junction")
    real_lstat = os.lstat

    def _fake_lstat(path: str | os.PathLike[str]):
        if str(path) == junction_path:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_file_attributes=0x400)
        if str(path) == str(directory):
            raise FileNotFoundError("should not be reached")
        return real_lstat(path)

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    assert windows_launcher._windows_fixed_dir_lacks_tg_exe(directory, candidate) is False


def test_windows_repair_skips_nonexistent_path_dir_before_managed_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_dir = tmp_path / "does-not-exist" / "bin"
    managed_dir = tmp_path / "managed-bin"
    managed_dir.mkdir()
    managed_native = managed_dir / "tg.exe"
    managed_native.write_bytes(b"managed")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{missing_dir};{managed_dir}")
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "2.1.19")
    monkeypatch.setattr(cli_main, "_native_tg_version_matches", lambda _exp, _act: True)
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: managed_native)
    monkeypatch.setattr(
        "tensor_grep.cli.native_frontdoor._native_tg_version_from_verified_bytes",
        lambda _bytes, _path: "tg 2.1.19",
    )

    result = windows_launcher._repair_windows_python_subprocess_launcher(allow_foreign_rename=False)
    assert result["status"] == "already_ok"
    assert result["foreign_path"] is None


@pytest.mark.parametrize("bad_size", [0, -5])
def test_nonpositive_chunk_size_rejected(tmp_path: Path, bad_size: int) -> None:
    src = tmp_path / "sample.py"
    src.write_text("x = 1\n", encoding="utf-8")
    index_dir = tmp_path / "idx"

    with pytest.raises(ValueError, match="chunk_size must be positive"):
        retrieval_chunker.chunk_file(str(src), chunk_size=bad_size)

    with pytest.raises(ValueError, match="chunk_size must be positive"):
        retrieval_chunker.chunk_file_with_status(str(src), chunk_size=bad_size)

    with pytest.raises(ValueError, match="chunk_size must be positive"):
        retrieval_chunker._chunk_file_line_windows_with_status(str(src), chunk_size=bad_size)

    with pytest.raises(ValueError, match="chunk_size must be positive"):
        semantic_index.build_and_save([str(src)], index_dir, chunk_size=bad_size)

    assert not index_dir.exists()


def test_content_digest_skips_oversized_and_bounds_growing_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from types import SimpleNamespace

    limit = 1024
    opened = False

    def _fail_open(*_args: object, **_kwargs: object) -> object:
        nonlocal opened
        opened = True
        raise AssertionError("should not open stat-oversized file")

    monkeypatch.setattr(semantic_index.os, "stat", lambda _p: SimpleNamespace(st_size=limit + 50))
    monkeypatch.setattr("builtins.open", _fail_open)
    digest_oversized = semantic_index._compute_content_digest(["huge.py"], max_bytes=limit)
    assert isinstance(digest_oversized, str) and len(digest_oversized) == 64
    assert not opened

    class _TracedBytes(io.BytesIO):
        def __init__(self, data: bytes) -> None:
            super().__init__(data)
            self.consumed = 0

        def close(self) -> None:
            self.consumed = self.tell()
            super().close()

    stream = _TracedBytes(b"x" * (limit + 200))
    monkeypatch.setattr(semantic_index.os, "stat", lambda _p: SimpleNamespace(st_size=limit))
    monkeypatch.setattr("builtins.open", lambda *_a, **_kw: stream)
    digest_grown = semantic_index._compute_content_digest(["grew.py"], max_bytes=limit)
    assert isinstance(digest_grown, str) and len(digest_grown) == 64
    assert stream.consumed == limit + 1
