"""Regression tests for Cycle 18 Slice A: Backends & I/O (F-01 through F-04)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ast_backend import (
    _NODE_TYPE_INDEX_FORMAT,
    _RESULT_CACHE_FORMAT,
    AstBackend,
)
from tensor_grep.backends.cpu_backend import (
    _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
    CPUBackend,
)
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.stringzilla_backend import (
    _STRING_INDEX_CACHE_FORMAT_VERSION,
    StringZillaBackend,
)
from tensor_grep.cli import main as tg_main
from tensor_grep.core.config import SearchConfig


def _rg_cmd(**kw: object) -> list[str]:
    backend = RipgrepBackend()
    with patch.object(backend, "_get_binary_name", return_value="rg"):
        return backend._build_cmd(
            file_path="a.txt",
            pattern="foo",
            config=SearchConfig(**kw),  # type: ignore[arg-type]
            json_mode=False,
        )


# ---------------------------------------------------------------------------
# F-01: RipgrepBackend._build_cmd() --pretty vs --color precedence
# ---------------------------------------------------------------------------


def test_f01_pretty_omits_default_color_auto() -> None:
    cmd = _rg_cmd(pretty=True)
    assert "--pretty" in cmd
    assert "--color" not in cmd


@pytest.mark.parametrize("color_value", ["auto", "never", "always", "ansi"])
def test_f01_pretty_forwards_explicit_color(color_value: str) -> None:
    cmd = _rg_cmd(pretty=True, color=color_value, color_explicit=True)
    assert "--pretty" in cmd
    idx = cmd.index("--color")
    assert cmd[idx : idx + 2] == ["--color", color_value]


@pytest.mark.parametrize("color_value", ["never", "always", "ansi"])
def test_f01_pretty_forwards_non_default_color_without_color_explicit(color_value: str) -> None:
    cmd = _rg_cmd(pretty=True, color=color_value)
    assert "--pretty" in cmd
    idx = cmd.index("--color")
    assert cmd[idx : idx + 2] == ["--color", color_value]


def test_f01_cli_search_sets_color_explicit_only_when_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("foo\n", encoding="utf-8")

    captured: list[tuple[SearchConfig, list[str]]] = []
    real_build_cmd = RipgrepBackend._build_cmd

    def _spy_build_cmd(
        self: RipgrepBackend,
        file_path: str,
        pattern: str,
        config: SearchConfig | None = None,
        json_mode: bool = False,
        **kwargs: object,
    ) -> list[str]:
        cmd = real_build_cmd(
            self,
            file_path,
            pattern,
            config=config,
            json_mode=json_mode,
            **kwargs,  # type: ignore[arg-type]
        )
        assert config is not None
        captured.append((config, cmd))
        return cmd

    monkeypatch.setattr(tg_main, "_can_delegate_to_native_tg_search", lambda *a, **k: False)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: True)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")
    monkeypatch.setattr(RipgrepBackend, "_build_cmd", _spy_build_cmd)
    monkeypatch.setattr(
        "tensor_grep.backends.ripgrep_backend.run_subprocess",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
    )

    runner = CliRunner()
    runner.invoke(tg_main.app, ["search", "--pretty", "foo", str(target)])
    runner.invoke(tg_main.app, ["search", "--pretty", "--color", "auto", "foo", str(target)])

    assert len(captured) == 2
    assert captured[0][0].pretty is True
    assert captured[0][0].color == "auto"
    assert captured[0][0].color_explicit is False
    assert "--pretty" in captured[0][1]
    assert "--color" not in captured[0][1]

    assert captured[1][0].pretty is True
    assert captured[1][0].color == "auto"
    assert captured[1][0].color_explicit is True
    assert "--pretty" in captured[1][1]
    assert "--color" in captured[1][1]


# ---------------------------------------------------------------------------
# F-02: StringZillaBackend._load_cached_index() validation
# ---------------------------------------------------------------------------


def _write_stringzilla_cache(
    backend: StringZillaBackend,
    target: Path,
    lines: list[object],
    trigram_index: dict[str, list[int]],
) -> None:
    sig = backend._build_file_signature(str(target))
    assert sig is not None
    cache_path = backend._get_index_cache_path(str(target), False, False)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "format_version": _STRING_INDEX_CACHE_FORMAT_VERSION,
        "file_signature": list(sig),
        "lines": lines,
        "trigram_index": trigram_index,
    }
    cache_path.write_text(json.dumps(payload), encoding="utf-8")


def test_f02_stringzilla_cache_rejects_non_str_lines_and_bad_postings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENSOR_GREP_STRING_INDEX_DIR", str(tmp_path / "cache"))
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

    backend = StringZillaBackend()
    StringZillaBackend._clear_shared_caches()

    # Positive control: valid str lines and strictly increasing postings load.
    _write_stringzilla_cache(backend, target, ["alpha", "beta", "gamma"], {"alp": [0, 2]})
    loaded = backend._load_cached_index(str(target), False, False)
    assert loaded == (["alpha", "beta", "gamma"], {"alp": [0, 2]})

    # Negative control 1: non-str line entry rejected.
    StringZillaBackend._clear_shared_caches()
    _write_stringzilla_cache(backend, target, ["alpha", 123, "gamma"], {"alp": [0]})
    assert backend._load_cached_index(str(target), False, False) is None

    # Negative control 2: unsorted postings rejected.
    StringZillaBackend._clear_shared_caches()
    _write_stringzilla_cache(backend, target, ["alpha", "beta", "gamma"], {"alp": [2, 1]})
    assert backend._load_cached_index(str(target), False, False) is None

    # Negative control 3: duplicate postings rejected.
    StringZillaBackend._clear_shared_caches()
    _write_stringzilla_cache(backend, target, ["alpha", "beta", "gamma"], {"alp": [1, 1]})
    assert backend._load_cached_index(str(target), False, False) is None


# ---------------------------------------------------------------------------
# F-03: CPUBackend & AstBackend reject non-str cached strings
# ---------------------------------------------------------------------------


def test_f03_cpu_backend_literal_index_rejects_non_str_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENSOR_GREP_CPU_REGEX_INDEX_DIR", str(tmp_path / "cache"))
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    backend = CPUBackend()
    CPUBackend._clear_shared_caches()
    sig = backend._build_file_signature(str(target))
    assert sig is not None
    cache_path = backend._get_prefilter_cache_path(str(target), False, sig)
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # Positive control
    cache_path.write_text(
        json.dumps({
            "format_version": _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
            "file_signature": list(sig),
            "lines": ["alpha", "beta"],
            "trigram_index": {"alp": [0]},
        }),
        encoding="utf-8",
    )
    assert backend._load_literal_index(str(target), False) == (["alpha", "beta"], {"alp": [0]})

    # Negative control
    CPUBackend._clear_shared_caches()
    cache_path.write_text(
        json.dumps({
            "format_version": _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
            "file_signature": list(sig),
            "lines": ["alpha", 999],
            "trigram_index": {"alp": [0]},
        }),
        encoding="utf-8",
    )
    assert backend._load_literal_index(str(target), False) is None


def test_f03_ast_backend_result_cache_rejects_non_str_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))
    target = tmp_path / "sample.py"
    target.write_text("def foo():\n    return 1\n", encoding="utf-8")

    backend = AstBackend()
    sig = list(backend._build_file_signature(str(target)))
    cache_path = backend._get_result_cache_path(str(target), "python", "identifier")
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # Positive control
    cache_path.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "matches": [
                {
                    "line_number": 1,
                    "text": "def foo():",
                    "file": str(target),
                    "start_byte": 4,
                    "end_byte": 7,
                }
            ],
            "total_files": 1,
            "total_matches": 1,
        }),
        encoding="utf-8",
    )
    loaded = backend._load_persistent_cached_result(str(target), "python", "identifier")
    assert loaded is not None
    assert loaded.matches[0].text == "def foo():"

    # Negative control 1: non-str text
    cache_path.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "matches": [{"line_number": 1, "text": 123, "file": str(target)}],
            "total_files": 1,
            "total_matches": 1,
        }),
        encoding="utf-8",
    )
    assert backend._load_persistent_cached_result(str(target), "python", "identifier") is None

    # Negative control 2: non-str file
    cache_path.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "matches": [{"line_number": 1, "text": "def foo():", "file": 456}],
            "total_files": 1,
            "total_matches": 1,
        }),
        encoding="utf-8",
    )
    assert backend._load_persistent_cached_result(str(target), "python", "identifier") is None


# ---------------------------------------------------------------------------
# F-04: AstBackend routes persistent caches through cache_identity helpers
# ---------------------------------------------------------------------------


def test_f04_ast_backend_uses_confined_cache_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))
    target = tmp_path / "sample.py"
    target.write_text("def foo():\n    return 1\n", encoding="utf-8")

    backend = AstBackend()
    sig = list(backend._build_file_signature(str(target)))
    result_cache = backend._get_result_cache_path(str(target), "python", "identifier")
    node_cache = backend._get_node_index_cache_path(str(target), "python")

    with patch(
        "tensor_grep.backends.ast_backend.write_persisted_search_cache",
        return_value=True,
    ) as mock_write:
        backend._write_json_cache_atomically(result_cache, {"ok": True}, str(target), "result")
        mock_write.assert_called_once()

    # Failure to write via confined helper is handled without raising.
    with patch(
        "tensor_grep.backends.ast_backend.write_persisted_search_cache",
        return_value=False,
    ) as mock_write_fail:
        backend._write_json_cache_atomically(result_cache, {"ok": True}, str(target), "result")
        mock_write_fail.assert_called_once()

    # Reads route through read_persisted_search_cache and fail closed on OSError.
    result_cache.parent.mkdir(parents=True, exist_ok=True)
    result_cache.write_text("{}", encoding="utf-8")
    node_cache.parent.mkdir(parents=True, exist_ok=True)
    node_cache.write_text(
        json.dumps({
            "format": _NODE_TYPE_INDEX_FORMAT,
            "file_signature": sig,
            "node_type_index": {"identifier": [[1, 4, 7]]},
        }),
        encoding="utf-8",
    )

    assert backend._load_persistent_node_type_index(str(target), "python") is not None
    backend._node_type_index_cache.clear()
    with patch(
        "tensor_grep.backends.ast_backend.read_persisted_search_cache",
        side_effect=OSError("confined read rejected"),
    ):
        assert backend._load_persistent_cached_result(str(target), "python", "identifier") is None
        assert backend._load_persistent_node_type_index(str(target), "python") is None


# ---------------------------------------------------------------------------
# Cycle 19 Slice A: L-01 through L-04
# ---------------------------------------------------------------------------


def test_l01_ast_backend_result_cache_rejects_mismatched_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))
    target = tmp_path / "sample.py"
    target.write_text("def foo():\n    return 1\n", encoding="utf-8")

    backend = AstBackend()
    sig = list(backend._build_file_signature(str(target)))
    cache_path = backend._get_result_cache_path(str(target), "python", "identifier")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    match_entry = {
        "line_number": 1,
        "text": "def foo():",
        "file": str(target),
        "start_byte": 4,
        "end_byte": 7,
    }

    # Negative control 1: total_matches != len(matches)
    cache_path.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "matches": [match_entry],
            "total_files": 1,
            "total_matches": 99,
        }),
        encoding="utf-8",
    )
    assert backend._load_persistent_cached_result(str(target), "python", "identifier") is None

    # Negative control 2: total_files != 1 when matches non-empty
    cache_path.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "matches": [match_entry],
            "total_files": 0,
            "total_matches": 1,
        }),
        encoding="utf-8",
    )
    assert backend._load_persistent_cached_result(str(target), "python", "identifier") is None

    # Negative control 3: total_files != 0 when matches empty
    cache_path.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "matches": [],
            "total_files": 1,
            "total_matches": 0,
        }),
        encoding="utf-8",
    )
    assert backend._load_persistent_cached_result(str(target), "python", "identifier") is None


def test_l02_rg_info_action_timeout_and_oserror_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    import typer

    from tensor_grep.cli.routers import search_helpers

    native_bin = tmp_path / "tg-native"
    native_bin.write_text("stub", encoding="utf-8")
    rg_bin = tmp_path / "rg"
    rg_bin.write_text("stub", encoding="utf-8")

    monkeypatch.delenv("TG_REEXEC_GUARD", raising=False)
    monkeypatch.setattr(tg_main, "resolve_native_tg_binary", lambda: native_bin)
    monkeypatch.setattr(tg_main, "resolve_ripgrep_binary", lambda: rg_bin)
    monkeypatch.setattr(
        "tensor_grep.cli.frontdoor_hops.child_env_or_refusal",
        lambda: ({"PATH": ""}, 0),
    )
    monkeypatch.setattr(
        "tensor_grep.cli.subprocess_policy.configured_ripgrep_timeout_seconds",
        lambda: 3.5,
    )

    # Case 1: native times out, fallback rg succeeds
    seen_timeouts: list[float | None] = []

    def _timeout_then_ok(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append(kwargs.get("timeout"))  # type: ignore[arg-type]
        if str(native_bin) in cmd[0]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=3.5)
        return subprocess.CompletedProcess(cmd, 0, stdout="rg-version\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _timeout_then_ok)
    with pytest.raises(typer.Exit) as exc:
        search_helpers._run_rg_compatible_info_action("--version", "missing")
    assert exc.value.exit_code == 0
    assert seen_timeouts == [3.5, 3.5]
    assert "rg-version" in capsys.readouterr().out

    # Case 2: all candidates time out -> Exit(124) with clean stderr
    def _always_timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=3.5)

    monkeypatch.setattr(subprocess, "run", _always_timeout)
    with pytest.raises(typer.Exit) as exc2:
        search_helpers._run_rg_compatible_info_action("--pcre2-version", "pcre2 unavailable")
    assert exc2.value.exit_code == 124
    assert "timed out" in capsys.readouterr().err

    # Case 3: OSError on native skips to rg
    def _oserror_then_ok(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if str(native_bin) in cmd[0]:
            raise OSError("exec format error")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok-after-oserror\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _oserror_then_ok)
    with pytest.raises(typer.Exit) as exc3:
        search_helpers._run_rg_compatible_info_action("--version", "missing")
    assert exc3.value.exit_code == 0
    assert "ok-after-oserror" in capsys.readouterr().out


def test_l03_search_command_raw_search_args_none_color_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import typer

    from tensor_grep.cli.routers.search import search_command

    target = tmp_path / "sample.txt"
    target.write_text("foo\n", encoding="utf-8")

    captured: list[tuple[SearchConfig, list[str]]] = []
    real_build_cmd = RipgrepBackend._build_cmd

    def _spy_build_cmd(
        self: RipgrepBackend,
        file_path: str,
        pattern: str,
        config: SearchConfig | None = None,
        json_mode: bool = False,
        **kwargs: object,
    ) -> list[str]:
        cmd = real_build_cmd(
            self,
            file_path,
            pattern,
            config=config,
            json_mode=json_mode,
            **kwargs,  # type: ignore[arg-type]
        )
        assert config is not None
        captured.append((config, cmd))
        return cmd

    monkeypatch.setattr(tg_main, "_can_delegate_to_native_tg_search", lambda *a, **k: False)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: True)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")
    monkeypatch.setattr(RipgrepBackend, "_build_cmd", _spy_build_cmd)
    monkeypatch.setattr(
        "tensor_grep.backends.ripgrep_backend.run_subprocess",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
    )

    direct_app = typer.Typer()
    direct_app.command()(search_command)

    runner = CliRunner()
    runner.invoke(direct_app, ["--pretty", "foo", str(target)])
    runner.invoke(direct_app, ["--pretty", "--color", "auto", "foo", str(target)])

    assert len(captured) == 2
    assert captured[0][0].color == "auto"
    assert captured[0][0].color_explicit is False
    assert "--color" not in captured[0][1]

    assert captured[1][0].color == "auto"
    assert captured[1][0].color_explicit is True
    assert "--color" in captured[1][1]


def test_l04_rust_backend_inverted_count_matches_delegation_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends import rust_backend as rb_mod
    from tensor_grep.core.result import SearchResult

    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    delegated_reasons: list[str] = []

    def _fake_delegate(
        file_path: str,
        pattern: str,
        config: SearchConfig | None,
        *,
        follow_symlinks: bool,
        pcre2: bool,
        reason: str,
    ) -> SearchResult:
        delegated_reasons.append(reason)
        return SearchResult(matches=[], total_files=0, total_matches=0)

    monkeypatch.setattr(rb_mod, "HAVE_RUST", True)
    monkeypatch.setattr(rb_mod, "_delegate_to_ripgrep", _fake_delegate)

    backend = rb_mod.RustCoreBackend()
    backend.search(str(target), "alpha", SearchConfig(count_matches=True, invert_match=True))

    assert len(delegated_reasons) == 1
    assert "inverted" in delegated_reasons[0].lower()
    assert "--count-matches" in delegated_reasons[0]
    assert (
        rb_mod._native_unsupported_reason(
            "alpha", SearchConfig(count_matches=True, invert_match=True), []
        )
        == delegated_reasons[0]
    )
