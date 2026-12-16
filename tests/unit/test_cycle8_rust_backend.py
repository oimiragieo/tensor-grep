"""Cycle 8 PR 2 regression tests: C8-02 and C8-09."""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.backends import rust_backend as rb
from tensor_grep.backends.base import BackendExecutionError, PassthroughExecutionError
from tensor_grep.backends.cpu_backend import InvalidRegexError
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.rust_backend import RustCoreBackend
from tensor_grep.cli.main import app
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import Pipeline
from tensor_grep.core.result import MatchLine, SearchResult


def _disable_native_tg(monkeypatch: pytest.MonkeyPatch) -> None:
    import tensor_grep.cli.main as cli_main_mod
    import tensor_grep.cli.routers.search_exec as search_exec_mod
    import tensor_grep.cli.runtime_paths as runtime_paths_mod

    runtime_paths_mod.resolve_native_tg_binary.cache_clear()
    monkeypatch.setattr(runtime_paths_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(search_exec_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(cli_main_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")


def _rg_or_skip() -> None:
    if resolve_ripgrep_binary() is None:
        pytest.skip("rg not installed")


def _rg_json_lines_for_matches(file_path: Path, lines: list[tuple[int, str]]) -> bytes:
    records = [
        json.dumps({
            "type": "begin",
            "data": {"path": {"text": str(file_path)}},
        })
    ]
    for line_no, text in lines:
        records.append(
            json.dumps({
                "type": "match",
                "data": {
                    "path": {"text": str(file_path)},
                    "lines": {"text": text + "\n"},
                    "line_number": line_no,
                    "absolute_offset": 0,
                    "submatches": [{"match": {"text": "tensor"}, "start": 0, "end": 6}],
                },
            })
        )
    records.append(
        json.dumps({
            "type": "end",
            "data": {"path": {"text": str(file_path)}, "stats": {"matched_lines": len(lines)}},
        })
    )
    return ("\n".join(records) + "\n").encode("utf-8")


def _stub_rg_search(
    monkeypatch: pytest.MonkeyPatch,
    responder: Callable[[list[str]], tuple[int, bytes]],
    *,
    pcre2: bool = True,
) -> list[list[str]]:
    seen_cmds: list[list[str]] = []
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: "rg")
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: pcre2)

    def _fake_run_subprocess(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        seen_cmds.append(list(cmd))
        returncode, stdout = responder(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=returncode, stdout=stdout, stderr=b""
        )

    monkeypatch.setattr("tensor_grep.backends.ripgrep_backend.run_subprocess", _fake_run_subprocess)
    return seen_cmds


# ---------------------------------------------------------------------------
# C8-02: RustCoreBackend aggregate/captured delegation & Pipeline routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"max_filesize": "100K", "json_mode": True},
        {"no_ignore_vcs": True, "json_mode": True},
        {"pcre2": True, "json_mode": True},
        {"max_filesize": "100K", "rank_bm25": True},
        {"no_ignore_vcs": True, "no_messages": True},
        {"max_filesize": "100K", "format_type": "json"},
        {"no_ignore_vcs": True, "count": True},
    ],
)
def test_c8_02_rust_backend_captured_search_delegates_to_ripgrep_instead_of_passthrough(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_kwargs: dict[str, object]
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha line\nbeta line\n", encoding="utf-8")

    class ForbidPassthroughNative:
        def execute_ripgrep(self, **_kwargs: object) -> int:
            raise AssertionError("captured search must not invoke streaming execute_ripgrep")

        def search(self, *_args: object, **_kwargs: object) -> list[tuple[int, str]]:
            raise AssertionError("should have delegated to RipgrepBackend")

        search_nofollow = search
        count_matches = search
        count_matches_nofollow = search

    monkeypatch.setattr(rb, "HAVE_RUST", True)
    monkeypatch.setattr(rb, "NativeRustBackend", ForbidPassthroughNative)

    expected = SearchResult(
        matches=[
            MatchLine(line_number=1, text="alpha line", file=str(sample)),
            MatchLine(line_number=2, text="beta line", file=str(sample)),
        ],
        matched_file_paths=[str(sample)],
        match_counts_by_file={str(sample): 2},
        total_files=1,
        total_matches=2,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )
    seen_calls: list[tuple[str | list[str], str, SearchConfig | None]] = []

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: True)

    def _fake_rg_search(
        _self: RipgrepBackend,
        file_path: str | list[str],
        pattern: str,
        config: SearchConfig | None = None,
    ) -> SearchResult:
        seen_calls.append((file_path, pattern, config))
        return expected

    monkeypatch.setattr(RipgrepBackend, "search", _fake_rg_search)

    cfg = SearchConfig(**config_kwargs)  # type: ignore[arg-type]
    result = RustCoreBackend().search(str(sample), "line", config=cfg)

    assert result is expected
    assert len(seen_calls) == 1
    assert seen_calls[0][0] == str(sample)
    assert seen_calls[0][1] == "line"
    assert len(result.matches) == 2
    assert result.total_matches == 2


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"max_filesize": "100K"},
        {"no_ignore_vcs": True},
        {"pcre2": True},
    ],
)
def test_c8_02_rust_backend_non_aggregate_negative_control_preserves_passthrough(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_kwargs: dict[str, object]
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha line\n", encoding="utf-8")
    passthrough_calls: list[dict[str, object]] = []

    class RecordingBridge:
        def execute_ripgrep(self, **kwargs: object) -> int:
            passthrough_calls.append(kwargs)
            return 2 if kwargs.get("patterns") == ["["] else 0

    monkeypatch.setattr(rb, "HAVE_RUST", True)
    monkeypatch.setattr(rb, "NativeRustBackend", RecordingBridge)
    monkeypatch.setattr(
        RipgrepBackend,
        "search",
        lambda *_a, **_kw: pytest.fail("non-aggregate direct search must use execute_ripgrep"),
    )

    cfg = SearchConfig(**config_kwargs)  # type: ignore[arg-type]
    ok = RustCoreBackend().search(str(sample), "alpha", config=cfg)
    assert len(passthrough_calls) == 1
    assert ok.total_matches == 1
    assert ok.matches == []

    with pytest.raises(PassthroughExecutionError, match="exit status 2"):
        RustCoreBackend().search(str(sample), "[", config=cfg)


@pytest.mark.parametrize(
    ("config_kwargs", "match_re"),
    [
        ({"max_filesize": "100K", "json_mode": True}, r"--max-filesize"),
        ({"pcre2": True, "json_mode": True}, r"PCRE2"),
    ],
)
def test_c8_02_rust_backend_captured_rg_absent_refuses_unchecked_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_kwargs: dict[str, object],
    match_re: str,
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha line\n", encoding="utf-8")

    class ForbidFallbackNative:
        def execute_ripgrep(self, **_kwargs: object) -> int:
            raise AssertionError("captured mode must not use execute_ripgrep")

        def search(self, *_args: object, **_kwargs: object) -> list[tuple[int, str]]:
            raise AssertionError("must fail closed rather than falling back")

        search_nofollow = search

    monkeypatch.setattr(rb, "HAVE_RUST", True)
    monkeypatch.setattr(rb, "NativeRustBackend", ForbidFallbackNative)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)

    with pytest.raises(PassthroughExecutionError, match=match_re):
        RustCoreBackend().search(str(sample), "alpha", config=SearchConfig(**config_kwargs))  # type: ignore[arg-type]


def test_c8_02_rust_backend_captured_pcre2_unsupported_by_rg_refuses_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha line\n", encoding="utf-8")

    class DummyNative:
        def execute_ripgrep(self, **_kwargs: object) -> int:
            raise AssertionError("captured mode must not use execute_ripgrep")

    monkeypatch.setattr(rb, "HAVE_RUST", True)
    monkeypatch.setattr(rb, "NativeRustBackend", DummyNative)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: False)

    with pytest.raises(PassthroughExecutionError, match="PCRE2"):
        RustCoreBackend().search(
            str(sample), "alpha", config=SearchConfig(pcre2=True, json_mode=True)
        )


def test_c8_02_rust_backend_captured_no_ignore_vcs_rg_absent_records_fallback_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha line\nbeta line\n", encoding="utf-8")

    class NativeFallbackOnly:
        def execute_ripgrep(self, **_kwargs: object) -> int:
            raise AssertionError("captured mode must not use execute_ripgrep")

        def search_nofollow(
            self,
            pattern: str,
            path: str,
            ignore_case: bool,
            fixed_strings: bool,
            invert_match: bool,
        ) -> list[tuple[int, str]]:
            assert pattern == "line"
            return [(1, "alpha line"), (2, "beta line")]

        search = search_nofollow

    monkeypatch.setattr(rb, "HAVE_RUST", True)
    monkeypatch.setattr(rb, "NativeRustBackend", NativeFallbackOnly)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)

    caplog.set_level(logging.WARNING, logger=rb.__name__)
    result = RustCoreBackend().search(
        str(sample), "line", config=SearchConfig(no_ignore_vcs=True, json_mode=True)
    )

    assert result.total_matches == 2
    assert [m.text for m in result.matches] == ["alpha line", "beta line"]
    assert result.fallback_reason is not None
    assert "RipgrepBackend" in result.fallback_reason
    assert caplog.text


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"max_filesize": "100K", "rank_bm25": True},
        {"no_ignore_vcs": True, "json_mode": True},
        {"max_filesize": "100K", "count": True},
        {"no_ignore_vcs": True, "count": True},
    ],
)
def test_c8_02_pipeline_routes_rust_limit_and_ignore_flags_to_rg_when_available(
    monkeypatch: pytest.MonkeyPatch, config_kwargs: dict[str, object]
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RustCoreBackend, "is_available", lambda _self: True)

    pipeline = Pipeline(
        force_cpu=True, config=SearchConfig(query_pattern="tensor", **config_kwargs)
    )  # type: ignore[arg-type]

    assert isinstance(pipeline.get_backend(), RipgrepBackend)
    assert pipeline.selected_backend_reason == "semantics_require_rg"


def test_c8_02_pipeline_keeps_rust_when_rg_absent_negative_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)
    monkeypatch.setattr(RustCoreBackend, "is_available", lambda _self: True)

    pipeline = Pipeline(
        force_cpu=True,
        config=SearchConfig(query_pattern="tensor", max_filesize="100K", fixed_strings=True),
    )

    assert isinstance(pipeline.get_backend(), RustCoreBackend)
    assert pipeline.selected_backend_reason == "force_cpu_rust"


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"max_filesize": "100K"},
        {"no_ignore_vcs": True},
    ],
)
def test_c8_02_pipeline_preserves_rust_for_non_aggregate_force_cpu_with_rg_available(
    monkeypatch: pytest.MonkeyPatch, config_kwargs: dict[str, object]
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RustCoreBackend, "is_available", lambda _self: True)

    pipeline = Pipeline(
        force_cpu=True,
        config=SearchConfig(query_pattern="tensor", **config_kwargs),  # type: ignore[arg-type]
    )

    assert isinstance(pipeline.get_backend(), RustCoreBackend)
    assert pipeline.selected_backend_reason == "force_cpu_rust"


def test_c8_02_cli_cpu_rank_json_invalid_max_filesize_rg_absent_fails_closed_no_cpu_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tensor_grep.backends.cpu_backend import CPUBackend

    _disable_native_tg(monkeypatch)
    sample = tmp_path / "doc.txt"
    sample.write_text("tensor first\ntensor second\n", encoding="utf-8")

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)
    monkeypatch.setattr(
        CPUBackend,
        "search",
        lambda *_args, **_kwargs: pytest.fail("must not fall back to CPUBackend"),
    )

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--rank",
            "--json",
            "--max-filesize",
            "invalid",
            "tensor",
            str(sample),
        ],
    )
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["error"] == "backend_error"
    assert "--max-filesize" in payload["detail"]


def test_c8_02_cli_cpu_rank_json_max_filesize_and_ndjson_with_stubbed_rg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _disable_native_tg(monkeypatch)
    sample = tmp_path / "doc.txt"
    sample.write_text("tensor first\ntensor second\ntensor third\n", encoding="utf-8")

    def _responder(cmd: list[str]) -> tuple[int, bytes]:
        assert "--json" in cmd
        assert "--max-filesize" in cmd
        return 0, _rg_json_lines_for_matches(sample, [(1, "tensor first"), (2, "tensor second")])

    _stub_rg_search(monkeypatch, _responder)

    runner = CliRunner()
    res_json = runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--rank",
            "--json",
            "--max-filesize",
            "100K",
            "-m",
            "2",
            "tensor",
            str(sample),
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["total_matches"] == 2
    assert len(payload["matches"]) == 2
    assert [m["line_number"] for m in payload["matches"]] == [1, 2]

    res_ndjson = runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--rank",
            "--ndjson",
            "--max-filesize",
            "100K",
            "-m",
            "2",
            "tensor",
            str(sample),
        ],
    )
    assert res_ndjson.exit_code == 0, res_ndjson.output
    ndjson_records = [json.loads(line) for line in res_ndjson.stdout.strip().splitlines()]
    assert len(ndjson_records) == 2
    assert [r["line_number"] for r in ndjson_records] == [1, 2]


def test_c8_02_cli_cpu_json_no_ignore_vcs_and_citations_with_real_rg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _rg_or_skip()
    _disable_native_tg(monkeypatch)

    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    ignored = tmp_path / "ignored.txt"
    ignored.write_text("tensor hit one\ntensor hit two\ntensor hit three\n", encoding="utf-8")

    runner = CliRunner()
    res_rank = runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--rank",
            "--json",
            "--max-filesize",
            "100K",
            "-m",
            "2",
            "tensor",
            str(ignored),
        ],
    )
    assert res_rank.exit_code == 0, res_rank.output
    rank_payload = json.loads(res_rank.stdout)
    assert rank_payload["total_matches"] == 2
    assert len(rank_payload["matches"]) == 2

    res_vcs = runner.invoke(
        app,
        ["search", "--cpu", "--json", "--no-ignore-vcs", "tensor", str(tmp_path)],
    )
    assert res_vcs.exit_code == 0, res_vcs.output
    vcs_payload = json.loads(res_vcs.stdout)
    assert vcs_payload["total_matches"] == 3
    assert len(vcs_payload["matches"]) == 3

    res_citations = runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--citations",
            "--json",
            "--max-filesize",
            "100K",
            "tensor",
            str(ignored),
        ],
    )
    assert res_citations.exit_code == 0, res_citations.output
    cit_payload = json.loads(res_citations.stdout)
    assert len(cit_payload["citations"]) >= 1


# ---------------------------------------------------------------------------
# C8-09: Binary notices and count fast-path honor max_count <= 0 after validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("max_count", [0, -1])
def test_c8_09_rust_backend_binary_file_honors_zero_and_nonpositive_max_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, max_count: int
) -> None:
    monkeypatch.setattr(rb, "HAVE_RUST", True)
    binary_file = tmp_path / "image.bin"
    binary_file.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\n")

    res_zero = RustCoreBackend().search(
        str(binary_file),
        "JFIF",
        config=SearchConfig(fixed_strings=True, max_count=max_count),
    )
    assert res_zero.total_matches == 0
    assert res_zero.total_files == 0
    assert res_zero.binary_match_files == 0
    assert res_zero.matches == []
    assert res_zero.routing_reason == "rust_binary_skipped"


def test_c8_09_rust_backend_binary_file_positive_control_max_count_1(
    tmp_path: Path,
) -> None:
    binary_file = tmp_path / "image.bin"
    binary_file.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\n")

    res_one = RustCoreBackend().search(
        str(binary_file),
        "JFIF",
        config=SearchConfig(fixed_strings=True, max_count=1),
    )
    assert res_one.total_matches == 1
    assert res_one.total_files == 1
    assert res_one.binary_match_files == 1
    assert len(res_one.matches) == 1
    assert res_one.matches[0].meta_variables == {"binary_notice": True}
    assert res_one.routing_reason == "rust_binary_notice"


def test_c8_09_rust_backend_binary_max_count_zero_still_validates_regex_and_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    binary_file = tmp_path / "image.bin"
    binary_file.write_bytes(b"\x80(\x00hidden")

    # Works both with real rg and without rg
    with pytest.raises(InvalidRegexError):
        RustCoreBackend().search(str(binary_file), "(", config=SearchConfig(max_count=0))

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(InvalidRegexError):
        RustCoreBackend().search(str(binary_file), "(", config=SearchConfig(max_count=0))

    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(
            str(binary_file), "hidden", config=SearchConfig(engine="bogus", max_count=0)
        )


@pytest.mark.parametrize("count_mode", [True, False])
@pytest.mark.parametrize("max_count", [0, -1])
def test_c8_09_rust_backend_text_and_count_honor_zero_and_nonpositive_max_count_after_validation(
    tmp_path: Path, count_mode: bool, max_count: int
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha\nalpha\n", encoding="utf-8")

    res = RustCoreBackend().search(
        str(sample),
        "alpha",
        config=SearchConfig(count=count_mode, max_count=max_count),
    )
    assert res.total_matches == 0
    assert res.total_files == 0
    assert res.matches == []
    assert res.matched_file_paths == []
    assert res.match_counts_by_file == {}

    # Validation still precedes zero-count suppression
    with pytest.raises(InvalidRegexError):
        RustCoreBackend().search(
            str(sample), "(", config=SearchConfig(count=count_mode, max_count=max_count)
        )
    missing = tmp_path / "missing.txt"
    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(
            str(missing), "alpha", config=SearchConfig(count=count_mode, max_count=max_count)
        )


def test_c8_09_cli_cpu_rank_json_binary_max_count_zero_vs_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _disable_native_tg(monkeypatch)
    binary_file = tmp_path / "logo.jpg"
    binary_file.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\n")

    runner = CliRunner()
    res_zero = runner.invoke(
        app,
        ["search", "--cpu", "--rank", "--json", "-F", "-m", "0", "JFIF", str(binary_file)],
    )
    assert res_zero.exit_code == 1, res_zero.output
    payload_zero = json.loads(res_zero.stdout)
    assert payload_zero["total_matches"] == 0
    assert payload_zero["total_files"] == 0
    assert payload_zero.get("binary_match_files", 0) == 0
    assert payload_zero["matches"] == []

    res_one = runner.invoke(
        app,
        ["search", "--cpu", "--rank", "--json", "-F", "-m", "1", "JFIF", str(binary_file)],
    )
    assert res_one.exit_code == 0, res_one.output
    payload_one = json.loads(res_one.stdout)
    assert payload_one["total_matches"] == 1
    assert payload_one["binary_match_files"] == 1
    assert len(payload_one["matches"]) == 1
