from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.cudf_backend import CuDFBackend, _process_chunk_on_device
from tensor_grep.backends.rg_json_render import render_json_record
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import citations
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import SearchResult

# ---------------------------------------------------------------------------
# C9-11: Multiline replacement citation spans
# ---------------------------------------------------------------------------


def _rg_match_record(
    path: Path,
    line_number: int,
    block_bytes: bytes,
    submatches: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "path": {"text": str(path)},
        "lines": {"text": block_bytes.decode("utf-8")},
        "line_number": line_number,
        "absolute_offset": 0,
        "submatches": submatches,
    }


def test_c9_11_multiline_replace_preserves_source_citation_range_pure(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("<!--\nrelease_docs_current_tag\nend\n", encoding="utf-8")
    block = b"<!--\nrelease_docs_current_tag\n"
    match_text = "<!--\nrelease_docs_current_tag"

    # -U -r tag
    rec_replace = _rg_match_record(
        sample,
        1,
        block,
        [{"match": {"text": match_text}, "replacement": {"text": "tag"}, "start": 0, "end": 29}],
    )
    entries_replace = render_json_record(
        rec_replace,
        "match",
        SearchConfig(multiline=True, replace_str="tag"),
        str(sample),
        b"\n",
    )
    assert len(entries_replace) == 1
    assert entries_replace[0].text == "tag"
    env_replace = citations.result_citations(
        SearchResult(matches=entries_replace, total_matches=len(entries_replace), total_files=1),
        tmp_path,
    )
    assert env_replace["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 2}]
    assert env_replace["omitted"] == 0

    # -U -o -r tag
    entries_only_replace = render_json_record(
        rec_replace,
        "match",
        SearchConfig(multiline=True, only_matching=True, replace_str="tag"),
        str(sample),
        b"\n",
    )
    assert len(entries_only_replace) == 1
    env_only_replace = citations.result_citations(
        SearchResult(
            matches=entries_only_replace,
            total_matches=len(entries_only_replace),
            total_files=1,
        ),
        tmp_path,
    )
    assert env_only_replace["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 2}]
    assert env_only_replace["omitted"] == 0


def test_c9_11_single_line_multiline_replacement_expansion_cites_only_source_line(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha\nbeta\n", encoding="utf-8")
    rec = _rg_match_record(
        sample,
        1,
        b"alpha\n",
        [{"match": {"text": "alpha"}, "replacement": {"text": "x\ny"}, "start": 0, "end": 5}],
    )
    entries = render_json_record(
        rec,
        "match",
        SearchConfig(multiline=True, replace_str="x\ny"),
        str(sample),
        b"\n",
        probe=lambda _block: True,
    )
    assert [m.text for m in entries] == ["x", "y"]
    assert [m.line_number for m in entries] == [1, 2]

    env = citations.result_citations(
        SearchResult(matches=entries, total_matches=len(entries), total_files=1),
        tmp_path,
    )
    assert env["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 1}]
    assert env["omitted"] == 0

    env_capped = citations.result_citations(
        SearchResult(matches=entries, total_matches=len(entries), total_files=1),
        tmp_path,
        max_results=1,
    )
    assert env_capped["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 1}]
    assert env_capped["omitted"] == 0


def test_c9_11_same_line_submatches_remain_distinct_under_citation_caps(tmp_path: Path) -> None:
    file_a = tmp_path / "a.txt"
    file_b = tmp_path / "b.txt"
    file_a.write_text("alpha beta\n", encoding="utf-8")
    file_b.write_text("gamma\n", encoding="utf-8")
    record = _rg_match_record(
        file_a,
        1,
        b"alpha beta\n",
        [
            {"match": {"text": "alpha"}, "replacement": {"text": "x\ny"}, "start": 0, "end": 5},
            {"match": {"text": "beta"}, "replacement": {"text": "z"}, "start": 6, "end": 10},
        ],
    )
    entries = render_json_record(
        record,
        "match",
        SearchConfig(multiline=True, only_matching=True, replace_str="x\ny"),
        str(file_a),
        b"\n",
        probe=lambda _block: True,
    )
    assert [(m.line_number, m.source_line, m.submatches[0]["start"]) for m in entries] == [
        (1, 1, 0),
        (2, 1, 0),
        (2, 1, 4),
    ]

    other = render_json_record(
        _rg_match_record(
            file_b,
            1,
            b"gamma\n",
            [{"match": {"text": "gamma"}, "replacement": {"text": "g"}, "start": 0, "end": 5}],
        ),
        "match",
        SearchConfig(multiline=True, only_matching=True, replace_str="g"),
        str(file_b),
        b"\n",
    )
    result = SearchResult(matches=[*entries, *other], total_matches=4, total_files=2)
    capped = citations.result_citations(result, tmp_path, max_results=1)
    assert [Path(item["path"]).name for item in capped["citations"]] == ["a.txt"]
    assert [(item["start_line"], item["end_line"]) for item in capped["citations"]] == [(1, 1)]
    assert capped["omitted"] == 2

    files_result = SearchResult(matches=[*other, *entries], total_matches=4, total_files=2)
    files_capped = citations.result_citations(files_result, tmp_path, max_files=1)
    assert [Path(item["path"]).name for item in files_capped["citations"]] == ["b.txt"]
    assert [(item["start_line"], item["end_line"]) for item in files_capped["citations"]] == [
        (1, 1)
    ]
    assert files_capped["omitted"] == 2


def test_c9_11_contracted_prefix_does_not_hide_expanded_match_citation(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_bytes(b"a\nb\ncd\ne\n")
    record = _rg_match_record(
        sample,
        1,
        b"a\nb\ncd\n",
        [
            {"match": {"text": "a\nb\nc"}, "replacement": {"text": "X\nY"}, "start": 0, "end": 5},
            {"match": {"text": "d"}, "replacement": {"text": "X\nY"}, "start": 5, "end": 6},
        ],
    )
    entries = render_json_record(
        record,
        "match",
        SearchConfig(multiline=True, only_matching=True, replace_str="X\nY"),
        str(sample),
        b"\n",
    )
    entries += render_json_record(
        _rg_match_record(
            sample,
            4,
            b"e\n",
            [{"match": {"text": "e"}, "replacement": {"text": "X\nY"}, "start": 0, "end": 1}],
        ),
        "match",
        SearchConfig(multiline=True, only_matching=True, replace_str="X\nY"),
        str(sample),
        b"\n",
        probe=lambda _block: True,
    )
    assert [(m.line_number, m.source_line, m.submatches[0]["start"]) for m in entries] == [
        (1, 1, 0),
        (2, 1, 0),
        (2, 3, 3),
        (3, 3, 3),
        (4, 4, 0),
        (5, 4, 0),
    ]
    result = SearchResult(matches=entries, total_matches=len(entries), total_files=1)
    capped = citations.result_citations(result, tmp_path, max_results=3)
    assert [(item["start_line"], item["end_line"]) for item in capped["citations"]] == [(1, 4)]
    assert capped["omitted"] == 0


def test_c9_11_multiline_controls_and_empty_replacement(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("<!--\nrelease_docs_current_tag\nend\n", encoding="utf-8")
    block = b"<!--\nrelease_docs_current_tag\n"
    match_text = "<!--\nrelease_docs_current_tag"

    # Control: -U -o without -r
    rec_plain = _rg_match_record(
        sample,
        1,
        block,
        [{"match": {"text": match_text}, "start": 0, "end": 29}],
    )
    entries_o = render_json_record(
        rec_plain,
        "match",
        SearchConfig(multiline=True, only_matching=True),
        str(sample),
        b"\n",
    )
    env_o = citations.result_citations(
        SearchResult(matches=entries_o, total_matches=len(entries_o), total_files=1),
        tmp_path,
    )
    assert env_o["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 2}]

    # Empty replacement -U -r '' leaving trailing newline produces one rendered blank row at 1-2
    rec_empty_repl = _rg_match_record(
        sample,
        1,
        block,
        [{"match": {"text": match_text}, "replacement": {"text": ""}, "start": 0, "end": 29}],
    )
    entries_empty = render_json_record(
        rec_empty_repl,
        "match",
        SearchConfig(multiline=True, replace_str=""),
        str(sample),
        b"\n",
    )
    assert len(entries_empty) == 1
    env_empty = citations.result_citations(
        SearchResult(matches=entries_empty, total_matches=len(entries_empty), total_files=1),
        tmp_path,
    )
    assert env_empty["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 2}]

    # Multi-submatch -U -o -r across two multiline spans in one sunk block
    multi_block = b"a\nb\nc\nd\n"
    rec_multi = _rg_match_record(
        sample,
        1,
        multi_block,
        [
            {"match": {"text": "a\nb"}, "replacement": {"text": "X"}, "start": 0, "end": 3},
            {"match": {"text": "c\nd"}, "replacement": {"text": "Y"}, "start": 4, "end": 7},
        ],
    )
    entries_multi = render_json_record(
        rec_multi,
        "match",
        SearchConfig(multiline=True, only_matching=True, replace_str="X"),
        str(sample),
        b"\n",
    )
    env_multi = citations.result_citations(
        SearchResult(matches=entries_multi, total_matches=len(entries_multi), total_files=1),
        tmp_path,
    )
    assert env_multi["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 4}]


def test_c9_11_cli_multiline_replacement_citations_with_rg(tmp_path: Path) -> None:
    if not RipgrepBackend().is_available():
        pytest.skip("ripgrep binary not available")

    sample = tmp_path / "sample.txt"
    sample.write_text("<!--\nrelease_docs_current_tag\nend\n", encoding="utf-8")

    for extra_flags in ([], ["-r", "tag"], ["-o"], ["-o", "-r", "tag"]):
        result = CliRunner().invoke(
            app,
            [
                "search",
                "--json",
                "--citations",
                "-U",
                *extra_flags,
                r"<!--\r?\nrelease_docs_current_tag",
                str(sample),
            ],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["citations"] == [{"path": "sample.txt", "start_line": 1, "end_line": 2}]

    # Single-line match expanded to 2 lines via -r 'x\ny' must still cite 1-1
    single = tmp_path / "single.txt"
    single.write_text("alpha\nbeta\n", encoding="utf-8")
    expanded = CliRunner().invoke(
        app,
        ["search", "--json", "--citations", "-U", "-r", "x\ny", "alpha", str(single)],
    )
    assert expanded.exit_code == 0, expanded.output
    expanded_payload = json.loads(expanded.stdout)
    assert expanded_payload["citations"] == [{"path": "single.txt", "start_line": 1, "end_line": 1}]
    assert expanded_payload["omitted"] == 0


# ---------------------------------------------------------------------------
# C9-12: CuDFBackend regex match citations
# ---------------------------------------------------------------------------


class _FakeIndex:
    def __init__(self, values: list[int]) -> None:
        self._values = values

    def to_pandas(self) -> list[int]:
        return list(self._values)


class _FakeMask:
    def __init__(self, values: list[bool]) -> None:
        self.values = values

    def __invert__(self) -> _FakeMask:
        return _FakeMask([not v for v in self.values])


class _FakeStrAccessor:
    def __init__(self, data: list[str]) -> None:
        self._data = data

    def contains(self, pattern: str, regex: bool = True, flags: int = 0) -> _FakeMask:
        import re

        compiled = re.compile(pattern, flags if regex else 0)
        return _FakeMask([bool(compiled.search(item)) for item in self._data])


class _FakeCuDFSeries:
    def __init__(self, data: list[str], indices: list[int] | None = None) -> None:
        self._data = list(data)
        self._indices = list(range(len(data))) if indices is None else list(indices)
        self.index = _FakeIndex(self._indices)
        self.str = _FakeStrAccessor(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __getitem__(self, mask: _FakeMask) -> _FakeCuDFSeries:
        paired = [
            (idx, text)
            for idx, text, keep in zip(self._indices, self._data, mask.values, strict=True)
            if keep
        ]
        return _FakeCuDFSeries([p[1] for p in paired], [p[0] for p in paired])

    def to_pandas(self) -> list[str]:
        return list(self._data)


def _install_fake_gpu_modules(
    monkeypatch: pytest.MonkeyPatch,
    lines_data: list[str],
    *,
    rust_bridge_mode: str = "ok",
) -> None:
    fake_cudf = types.ModuleType("cudf")
    fake_cudf.Series = types.SimpleNamespace(from_arrow=lambda arr: _FakeCuDFSeries(list(arr)))  # type: ignore[attr-defined]
    fake_cudf.read_text = lambda *_a, **_kw: _FakeCuDFSeries(lines_data)  # type: ignore[attr-defined]

    class _FakeDevice:
        compute_capability = "89"

        def __init__(self, _dev_id: int) -> None:
            pass

        def __enter__(self) -> _FakeDevice:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    fake_cupy = types.ModuleType("cupy")
    fake_cupy.cuda = types.SimpleNamespace(Device=_FakeDevice)  # type: ignore[attr-defined]

    fake_pa = types.ModuleType("pyarrow")
    fake_pa.array = lambda cap: cap  # type: ignore[attr-defined]

    fake_rmm = types.ModuleType("rmm")
    fake_rmm.reinitialize = lambda **_kw: None  # type: ignore[attr-defined]

    fake_rust = types.ModuleType("tensor_grep.rust_core")
    if rust_bridge_mode == "ok":
        fake_rust.read_mmap_to_arrow = lambda _path: lines_data  # type: ignore[attr-defined]
        fake_rust.read_mmap_to_arrow_chunked = lambda _path, _chunk: [lines_data]  # type: ignore[attr-defined]
    elif rust_bridge_mode == "runtime_error":

        def _boom(_path: str) -> list[str]:
            raise RuntimeError("bridge unavailable")

        fake_rust.read_mmap_to_arrow = _boom  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "cudf", fake_cudf)
    monkeypatch.setitem(sys.modules, "cupy", fake_cupy)
    monkeypatch.setitem(sys.modules, "pyarrow", fake_pa)
    monkeypatch.setitem(sys.modules, "rmm", fake_rmm)
    if rust_bridge_mode == "import_error":
        monkeypatch.setitem(sys.modules, "tensor_grep.rust_core", None)  # type: ignore[arg-type]
    else:
        monkeypatch.setitem(sys.modules, "tensor_grep.rust_core", fake_rust)


@pytest.mark.parametrize(
    "mode", ["zero_copy", "import_error_fallback", "runtime_fallback", "chunked"]
)
def test_c9_12_cudf_backend_all_paths_emit_regex_citations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    target = tmp_path / "README.md"
    lines_data = ["header line", "release_docs_current_tag", "footer line"]
    target.write_text("\n".join(lines_data) + "\n", encoding="utf-8")

    if mode == "zero_copy":
        _install_fake_gpu_modules(monkeypatch, lines_data, rust_bridge_mode="ok")
        backend = CuDFBackend(chunk_sizes_mb=[512], device_ids=[0])
    elif mode == "import_error_fallback":
        _install_fake_gpu_modules(monkeypatch, lines_data, rust_bridge_mode="import_error")
        backend = CuDFBackend(chunk_sizes_mb=[512], device_ids=[0])
    elif mode == "runtime_fallback":
        _install_fake_gpu_modules(monkeypatch, lines_data, rust_bridge_mode="runtime_error")
        backend = CuDFBackend(chunk_sizes_mb=[512], device_ids=[0])
    else:
        _install_fake_gpu_modules(monkeypatch, lines_data, rust_bridge_mode="ok")
        monkeypatch.setattr("os.path.getsize", lambda _p: 20 * 1024 * 1024)
        monkeypatch.setattr(
            "tensor_grep.core.hardware.memory_manager.MemoryManager.get_vram_budget_mb",
            lambda _self: 1,
        )
        backend = CuDFBackend(chunk_sizes_mb=[1], device_ids=[0])

    result = backend.search(
        str(target), r"release.docs", SearchConfig(query_pattern=r"release.docs")
    )
    assert len(result.matches) == 1
    assert result.matches[0].line_number == 2
    assert result.matches[0].citation_matched is True

    env = citations.result_citations(
        result, tmp_path, query_pattern=r"release.docs", fixed_strings=False
    )
    assert env["citations"] == [{"path": "README.md", "start_line": 2, "end_line": 2}]
    assert env["omitted"] == 0


def test_c9_12_cudf_distributed_worker_sets_citation_matched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "README.md"
    lines_data = ["unrelated", "release_docs_current_tag"]
    target.write_text("\n".join(lines_data) + "\n", encoding="utf-8")
    _install_fake_gpu_modules(monkeypatch, lines_data, rust_bridge_mode="ok")

    matches, total_lines = _process_chunk_on_device(
        0,
        str(target),
        0,
        target.stat().st_size,
        r"release.docs",
        SearchConfig(query_pattern=r"release.docs"),
        configure_env=False,
    )
    assert total_lines == 2
    assert len(matches) == 1
    assert matches[0].citation_matched is True

    env = citations.result_citations(
        SearchResult(matches=matches, total_matches=1, total_files=1),
        tmp_path,
        query_pattern=r"release.docs",
    )
    assert env["citations"] == [{"path": "README.md", "start_line": 2, "end_line": 2}]
    assert env["omitted"] == 0


def test_c9_12_cudf_invert_match_negative_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "sample.txt"
    lines_data = ["release_docs_current_tag", "other_line"]
    target.write_text("\n".join(lines_data) + "\n", encoding="utf-8")
    _install_fake_gpu_modules(monkeypatch, lines_data, rust_bridge_mode="ok")

    backend = CuDFBackend(chunk_sizes_mb=[512], device_ids=[0])
    result = backend.search(
        str(target), r"release.docs", SearchConfig(query_pattern=r"release.docs", invert_match=True)
    )
    assert [m.text for m in result.matches] == ["other_line"]
    assert all(m.citation_matched is True for m in result.matches)


# ---------------------------------------------------------------------------
# C9-13: Native LSP DocumentSymbol / definition end ranges
# ---------------------------------------------------------------------------


def _lsp_open(server: Any, path: Path, text: str, encoding: str = "utf-16") -> str:
    from lsprotocol.types import (
        ClientCapabilities,
        DidOpenTextDocumentParams,
        GeneralClientCapabilities,
        InitializeParams,
        PositionEncodingKind,
        TextDocumentItem,
    )

    from tensor_grep.cli.lsp_server import INITIALIZE, did_open, initialize

    enc_kind = {
        "utf-16": PositionEncodingKind.Utf16,
        "utf-8": PositionEncodingKind.Utf8,
        "utf-32": PositionEncodingKind.Utf32,
    }[encoding]
    server.feature(INITIALIZE)(initialize)
    init_params = InitializeParams(
        capabilities=ClientCapabilities(
            general=GeneralClientCapabilities(position_encodings=[enc_kind])
        )
    )
    gen = server.protocol.lsp_initialize(init_params)
    send_value = None
    while True:
        try:
            handler, args, kwargs = gen.send(send_value)
        except StopIteration:
            break
        send_value = handler(*(args or ()), **(kwargs or {}))
    assert server._position_encoding == encoding
    uri = path.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=uri,
                language_id="python",
                version=1,
                text=text,
            )
        ),
    )
    return uri


def test_c9_13_native_document_symbol_multiline_ranges_and_selection_range(tmp_path: Path) -> None:
    pytest.importorskip("lsprotocol.types")
    pytest.importorskip("pygls.lsp.server")
    from lsprotocol.types import (
        DocumentSymbol,
        DocumentSymbolParams,
        Position,
        Range,
        TextDocumentIdentifier,
    )

    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, document_symbol

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    src = "def _explicit_rg_format_requested(\n    a: int,\n    b: int,\n):\n    return a + b\n"
    mod_path = tmp_path / "mod.py"
    mod_path.write_text(src, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = _lsp_open(server, mod_path, src)
    symbols = document_symbol(
        server, DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri))
    )
    assert len(symbols) == 1
    sym = symbols[0]
    assert isinstance(sym, DocumentSymbol)
    assert sym.name == "_explicit_rg_format_requested"
    assert sym.range == Range(
        start=Position(line=0, character=0),
        end=Position(line=4, character=len("    return a + b")),
    )
    assert sym.selection_range == Range(
        start=Position(line=0, character=4),
        end=Position(line=0, character=33),
    )


def test_c9_13_native_document_symbol_short_end_line_not_exceeded(tmp_path: Path) -> None:
    pytest.importorskip("lsprotocol.types")
    pytest.importorskip("pygls.lsp.server")
    from lsprotocol.types import (
        DocumentSymbol,
        DocumentSymbolParams,
        Position,
        Range,
        TextDocumentIdentifier,
    )

    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, document_symbol

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    src = "def very_long_function_name_exceeding_end():\n    pass\n"
    mod_path = tmp_path / "short_end.py"
    mod_path.write_text(src, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = _lsp_open(server, mod_path, src)
    symbols = document_symbol(
        server, DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri))
    )
    assert len(symbols) == 1
    sym = symbols[0]
    assert isinstance(sym, DocumentSymbol)
    assert sym.range == Range(
        start=Position(line=0, character=0),
        end=Position(line=1, character=len("    pass")),
    )
    assert sym.selection_range == Range(
        start=Position(line=0, character=4),
        end=Position(line=0, character=4 + len("very_long_function_name_exceeding_end")),
    )


@pytest.mark.parametrize(
    ("encoding", "expected_end_char"),
    [
        ("utf-16", 12),  # "    x = '" (9) + '🚀' (2 UTF-16 units) + "'" (1) = 12
        ("utf-8", 14),  # "    x = '" (9) + '🚀' (4 UTF-8 bytes) + "'" (1) = 14
    ],
)
def test_c9_13_native_document_symbol_end_col_respects_negotiated_encoding(
    tmp_path: Path, encoding: str, expected_end_char: int
) -> None:
    pytest.importorskip("lsprotocol.types")
    pytest.importorskip("pygls.lsp.server")
    from lsprotocol.types import (
        DocumentSymbol,
        DocumentSymbolParams,
        Position,
        Range,
        TextDocumentIdentifier,
    )

    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, document_symbol

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    src = "def rocket():\n    x = '🚀'\n"
    mod_path = tmp_path / "rocket.py"
    mod_path.write_text(src, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = _lsp_open(server, mod_path, src, encoding=encoding)
    symbols = document_symbol(
        server, DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri))
    )
    assert len(symbols) == 1
    sym = symbols[0]
    assert isinstance(sym, DocumentSymbol)
    assert sym.range == Range(
        start=Position(line=0, character=0),
        end=Position(line=1, character=expected_end_char),
    )


def test_c9_13_native_definition_uses_identifier_range_for_multiline_def(tmp_path: Path) -> None:
    pytest.importorskip("lsprotocol.types")
    pytest.importorskip("pygls.lsp.server")
    from lsprotocol.types import DefinitionParams, Position, Range, TextDocumentIdentifier

    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, definition

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    src = (
        "def very_long_function_name_exceeding_end(\n"
        "    value: int,\n"
        "):\n"
        "    return value\n\n"
        "res = very_long_function_name_exceeding_end(1)\n"
    )
    mod_path = tmp_path / "defs.py"
    mod_path.write_text(src, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = _lsp_open(server, mod_path, src)
    locs = definition(
        server,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=5, character=8),
        ),
    )
    assert len(locs) == 1
    assert locs[0].range == Range(
        start=Position(line=0, character=4),
        end=Position(line=0, character=4 + len("very_long_function_name_exceeding_end")),
    )


def test_c9_13_symbol_ranges_edge_cases_and_bounds() -> None:
    pytest.importorskip("lsprotocol.types")
    from lsprotocol.types import Position, Range

    from tensor_grep.cli.lsp_symbol_ranges import (
        clamp_location_from_entry,
        document_symbol_ranges,
    )

    # Empty trailing line and out-of-bounds end_line clamped cleanly
    loc = clamp_location_from_entry(
        {"file": "a.py", "line": 1, "end_line": 99, "name": "very_long_name"},
        text="def very_long_name():\n",
        encoding="utf-16",
        path_to_uri=lambda p: f"file:///{p}",
    )
    assert loc.range == Range(
        start=Position(line=0, character=0),
        end=Position(line=1, character=0),
    )

    # Selection range guaranteed inside full range even if parser end_line is truncated
    full_range, sel_range = document_symbol_ranges(
        {"file": "a.py", "line": 1, "end_line": 1, "name": "foo", "column": 10},
        text="def foo():\n    pass\n",
        encoding="utf-16",
        path_to_uri=lambda p: f"file:///{p}",
    )
    assert (full_range.start.line, full_range.start.character) <= (
        sel_range.start.line,
        sel_range.start.character,
    )
    assert (sel_range.end.line, sel_range.end.character) <= (
        full_range.end.line,
        full_range.end.character,
    )


def test_multiline_symbol_without_source_includes_final_line() -> None:
    pytest.importorskip("lsprotocol.types")
    from lsprotocol.types import Position, Range

    from tensor_grep.cli.lsp_symbol_ranges import clamp_location_from_entry

    loc = clamp_location_from_entry(
        {"file": "a.py", "line": 2, "end_line": 5, "name": "very_long_name"},
        text=None,
        encoding="utf-16",
        path_to_uri=lambda p: f"file:///{p}",
    )
    assert loc.range == Range(
        start=Position(line=1, character=0),
        end=Position(line=5, character=0),
    )


def test_c9_11_citations_caps_collapse_subsequent_multiline_expansions(tmp_path: Path) -> None:
    file_a = tmp_path / "a.txt"
    file_b = tmp_path / "b.txt"
    file_a.write_text("alpha\nbeta\ngamma\ndelta\nepsilon\nzeta\n", encoding="utf-8")
    file_b.write_text("alpha\nbeta\n", encoding="utf-8")

    rec_a1 = _rg_match_record(
        file_a,
        1,
        b"alpha\n",
        [{"match": {"text": "alpha"}, "replacement": {"text": "x\ny"}, "start": 0, "end": 5}],
    )
    rec_a2 = _rg_match_record(
        file_a,
        5,
        b"epsilon\n",
        [{"match": {"text": "epsilon"}, "replacement": {"text": "p\nq"}, "start": 0, "end": 7}],
    )
    entries_a = [
        *render_json_record(
            rec_a1,
            "match",
            SearchConfig(multiline=True, replace_str="x\ny"),
            str(file_a),
            b"\n",
            probe=lambda _block: True,
        ),
        *render_json_record(
            rec_a2,
            "match",
            SearchConfig(multiline=True, replace_str="x\ny"),
            str(file_a),
            b"\n",
            probe=lambda _block: True,
        ),
    ]
    assert len(entries_a) == 4

    env_max_results = citations.result_citations(
        SearchResult(matches=entries_a, total_matches=len(entries_a), total_files=1),
        tmp_path,
        max_results=1,
    )
    assert env_max_results["citations"] == [{"path": "a.txt", "start_line": 1, "end_line": 1}]
    assert env_max_results["omitted"] == 1

    env_zero_results = citations.result_citations(
        SearchResult(matches=entries_a[:2], total_matches=2, total_files=1),
        tmp_path,
        max_results=0,
    )
    assert env_zero_results["citations"] == []
    assert env_zero_results["omitted"] == 1

    rec_b1 = _rg_match_record(
        file_b,
        1,
        b"alpha\n",
        [{"match": {"text": "alpha"}, "replacement": {"text": "u\nv"}, "start": 0, "end": 5}],
    )
    entries_two_files = [
        *entries_a[:2],
        *render_json_record(
            rec_b1,
            "match",
            SearchConfig(multiline=True, replace_str="u\nv"),
            str(file_b),
            b"\n",
            probe=lambda _block: True,
        ),
    ]
    assert len(entries_two_files) == 4

    env_max_files = citations.result_citations(
        SearchResult(
            matches=entries_two_files, total_matches=len(entries_two_files), total_files=2
        ),
        tmp_path,
        max_files=1,
    )
    assert env_max_files["citations"] == [{"path": "a.txt", "start_line": 1, "end_line": 1}]
    assert env_max_files["omitted"] == 1

    env_zero_files = citations.result_citations(
        SearchResult(matches=entries_a[:2], total_matches=2, total_files=1),
        tmp_path,
        max_files=0,
    )
    assert env_zero_files["citations"] == []
    assert env_zero_files["omitted"] == 1


def test_c9_13_document_symbol_parses_once_for_multiple_python_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("lsprotocol.types")
    pytest.importorskip("pygls.lsp.server")
    import ast

    from lsprotocol.types import (
        DocumentSymbol,
        DocumentSymbolParams,
        Position,
        Range,
        TextDocumentIdentifier,
    )

    from tensor_grep.cli import lsp_rename_spans
    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, document_symbol

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    src = (
        "def alpha():\n"
        "    return 1\n\n"
        "def beta():\n"
        "    return 2\n\n"
        "def gamma():\n"
        "    return 3\n\n"
        "class Delta:\n"
        "    pass\n"
    )
    mod_path = tmp_path / "multi.py"
    mod_path.write_text(src, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = _lsp_open(server, mod_path, src)

    real_ast_parse = ast.parse
    parse_calls = 0

    def counting_ast_parse(*args: Any, **kwargs: Any) -> ast.AST:
        nonlocal parse_calls
        parse_calls += 1
        return real_ast_parse(*args, **kwargs)

    per_symbol_calls = 0

    def counting_extract(*args: Any, **kwargs: Any) -> Any:
        nonlocal per_symbol_calls
        per_symbol_calls += 1
        return None

    monkeypatch.setattr(ast, "parse", counting_ast_parse)
    monkeypatch.setattr(
        lsp_rename_spans, "extract_ast_identifier_spans_for_symbol", counting_extract
    )

    symbols = document_symbol(
        server, DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri))
    )
    assert len(symbols) == 4
    assert all(isinstance(sym, DocumentSymbol) for sym in symbols)
    # 1 parse for cold repo-map build + 1 parse for all 4 symbols' AST spans (never 1 + 4)
    assert parse_calls == 2
    assert per_symbol_calls == 0

    parse_calls = 0
    symbols_warm = document_symbol(
        server, DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri))
    )
    assert len(symbols_warm) == 4
    assert parse_calls == 1
    assert per_symbol_calls == 0
    by_name = {sym.name: sym for sym in symbols if isinstance(sym, DocumentSymbol)}
    assert by_name["alpha"].selection_range == Range(
        start=Position(line=0, character=4), end=Position(line=0, character=9)
    )
    assert by_name["Delta"].selection_range == Range(
        start=Position(line=9, character=6), end=Position(line=9, character=11)
    )


def test_c9_13_document_symbol_parses_once_for_multiple_js_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("lsprotocol.types")
    pytest.importorskip("pygls.lsp.server")
    pytest.importorskip("tree_sitter_javascript")
    import dataclasses

    from lsprotocol.types import (
        DidOpenTextDocumentParams,
        DocumentSymbol,
        DocumentSymbolParams,
        Position,
        Range,
        TextDocumentIdentifier,
        TextDocumentItem,
    )

    from tensor_grep.cli import lang_registry, lsp_rename_spans
    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, did_open, document_symbol

    (tmp_path / "package.json").write_text('{"name":"demo","version":"0.1.0"}\n', encoding="utf-8")
    src = (
        "function one() {\n  return 1;\n}\n"
        "function two() {\n  return 2;\n}\n"
        "function three() {\n  return 3;\n}\n"
    )
    js_path = tmp_path / "multi.js"
    js_path.write_text(src, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = js_path.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(uri=uri, language_id="javascript", version=1, text=src)
        ),
    )
    # Warm repo-map cache so only document_symbol's span extraction parses the JS file
    assert (
        len(
            document_symbol(
                server, DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri))
            )
        )
        == 3
    )

    spec = lang_registry.spec_for_path(str(js_path))
    assert spec is not None and spec.parser_for_path is not None
    real_parser = spec.parser_for_path(js_path)
    assert real_parser is not None
    parse_calls = 0

    class _CountingParser:
        def parse(self, source_bytes: bytes) -> Any:
            nonlocal parse_calls
            parse_calls += 1
            return real_parser.parse(source_bytes)

    counting_spec = dataclasses.replace(spec, parser_for_path=lambda _path: _CountingParser())
    monkeypatch.setattr(lsp_rename_spans, "_spec_for_path_ensured", lambda _path: counting_spec)
    symbols = document_symbol(
        server, DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri))
    )
    assert len(symbols) == 3
    assert parse_calls == 1
    by_name = {sym.name: sym for sym in symbols if isinstance(sym, DocumentSymbol)}
    assert by_name["one"].selection_range == Range(
        start=Position(line=0, character=9), end=Position(line=0, character=12)
    )
    assert by_name["three"].selection_range == Range(
        start=Position(line=6, character=9), end=Position(line=6, character=14)
    )


@pytest.mark.parametrize(
    ("src", "expected_columns"),
    [
        ("function f() {} { function f() {\n return 1;\n} }\n", {0: 9, 2: 27}),
        ("function f() { function f() {\n return 1;\n}\n}\n", {2: 24, 3: 9}),
    ],
)
def test_document_symbol_same_line_duplicate_names_select_their_own_declaration(
    tmp_path: Path, src: str, expected_columns: dict[int, int]
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    from lsprotocol.types import DocumentSymbolParams, Position, Range, TextDocumentIdentifier

    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, document_symbol

    (tmp_path / "package.json").write_text('{"name":"demo","version":"0.1.0"}\n')
    path = tmp_path / "duplicate.js"
    path.write_text(src)
    server = TensorGrepLSPServer("test", "v1")
    symbols = document_symbol(
        server,
        DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=path.resolve().as_uri())),
    )

    assert len(symbols) == 2
    by_end_line = {symbol.range.end.line: symbol for symbol in symbols}
    assert set(by_end_line) == set(expected_columns)
    for end_line, column in expected_columns.items():
        assert by_end_line[end_line].selection_range == Range(
            start=Position(line=0, character=column),
            end=Position(line=0, character=column + 1),
        )
