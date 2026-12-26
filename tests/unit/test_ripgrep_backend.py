import errno
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.core.config import ConfigurationError, SearchConfig


@pytest.mark.parametrize(
    "entry_point", ["search", "search_passthrough", "_search_counts", "_search_files_with_matches"]
)
def test_direct_search_rejects_negative_max_count_before_rg(entry_point: str) -> None:
    backend = RipgrepBackend()
    with pytest.raises(ConfigurationError, match="max_count must not be negative"):
        getattr(backend, entry_point)([], "needle", SearchConfig(max_count=-1))


def test_should_include_before_and_after_context_flags():
    backend = RipgrepBackend()
    config = SearchConfig(before_context=2, after_context=3)

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""
    mock_result.stderr = ""

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        backend.search("test.log", "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "-B" in cmd and "2" in cmd
    assert "-A" in cmd and "3" in cmd


def test_should_forward_no_ignore_flag():
    backend = RipgrepBackend()
    config = SearchConfig(no_ignore=True)

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""
    mock_result.stderr = ""

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        backend.search("test.log", "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--no-ignore" in cmd


# --- Task #269: RipgrepBackend._build_cmd root-ignore-file injection --------------------------
# Mirrors rust_core/src/rg_passthrough.rs's own `root_ignore_file_args` unit tests (task #264 /
# PR #744): `_build_cmd` is the second of two Python-only rg-passthrough implementations
# reachable whenever no compiled native `tg` binary is discoverable, and shares the same
# `.gitignore`-outside-git-repo defect the compiled binary's rg-passthrough already closed.


def test_build_cmd_injects_root_gitignore_outside_git_repo(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()
    config = SearchConfig()

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
        )

    flag_index = cmd.index("--ignore-file")
    assert cmd[flag_index + 1] == str(tmp_path / ".gitignore")


def test_build_cmd_empty_when_no_ignore_files_present(tmp_path: Path) -> None:
    backend = RipgrepBackend()
    config = SearchConfig()

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
        )

    assert "--ignore-file" not in cmd


def test_build_cmd_no_ignore_suppresses_root_ignore_injection(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()
    config = SearchConfig(no_ignore=True)

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
        )

    assert "--ignore-file" not in cmd


def test_build_cmd_no_ignore_files_suppresses_root_ignore_injection(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()
    config = SearchConfig(no_ignore_files=True)

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
        )

    assert "--ignore-file" not in cmd


def test_build_cmd_no_ignore_vcs_skips_only_gitignore(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    (tmp_path / ".ignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()
    config = SearchConfig(no_ignore_vcs=True)

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
        )

    values = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--ignore-file"]
    assert not any(v.endswith(".gitignore") for v in values), values
    assert any(v.endswith(".ignore") for v in values), values


def test_build_cmd_no_ignore_dot_skips_ignore_and_rgignore_not_gitignore(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    (tmp_path / ".ignore").write_text("skipme.txt\n", encoding="utf-8")
    (tmp_path / ".rgignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()
    config = SearchConfig(no_ignore_dot=True)

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
        )

    values = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--ignore-file"]
    assert any(v.endswith(".gitignore") for v in values), values
    assert not any(v.endswith(".ignore") and not v.endswith(".rgignore") for v in values), values
    assert not any(v.endswith(".rgignore") for v in values), values


def test_build_cmd_covers_every_explicit_root(tmp_path: Path) -> None:
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    (root_b / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()
    config = SearchConfig()

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(root_a), str(root_b)], pattern="needle", config=config, json_mode=True
        )

    assert sum(1 for tok in cmd if tok == "--ignore-file") == 2


# Task #269 independent-gate finding (BLOCKING on first pass): `config.unrestricted` (rg's
# `-u`/`-uu`/`-uuu`, forwarded verbatim further below in `_build_cmd` via
# `cmd.append("-" + "u" * config.unrestricted)` -- referenced by SHAPE, not a line number, per
# the NB-2 lesson from this task's independent gate: a raw line-number citation drifted stale
# within days of being written) is a documented ALIAS for `--no-ignore`, but `_build_cmd` only checked
# `config.no_ignore` when gating the new root-ignore-file injection -- so `-u` alone left the
# injected `--ignore-file` in place, and since `--ignore-file` is NOT cancelled by `--no-ignore`
# (see `rg_root_ignore.py`'s docstring), `-u` silently resurrected the ignored files. `-u` must
# return the SAME cmd shape as `--no-ignore` with respect to this injection.
def test_build_cmd_unrestricted_suppresses_root_ignore_injection(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()
    config = SearchConfig(unrestricted=1)

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
        )

    assert "--ignore-file" not in cmd
    assert "-u" in cmd


def test_build_cmd_unrestricted_double_and_triple_suppress_root_ignore_injection(
    tmp_path: Path,
) -> None:
    (tmp_path / ".gitignore").write_text("skipme.txt\n", encoding="utf-8")
    backend = RipgrepBackend()

    for level, flag in ((2, "-uu"), (3, "-uuu")):
        config = SearchConfig(unrestricted=level)
        with patch.object(backend, "_get_binary_name", return_value="rg"):
            cmd = backend._build_cmd(
                file_path=[str(tmp_path)], pattern="needle", config=config, json_mode=True
            )
        assert "--ignore-file" not in cmd, (level, cmd)
        assert flag in cmd, (level, cmd)


def test_json_context_events_do_not_inflate_match_totals():
    backend = RipgrepBackend()
    config = SearchConfig(context=1)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = "\n".join([
        '{"type":"begin","data":{"path":{"text":"app.log"}}}',
        '{"type":"context","data":{"path":{"text":"app.log"},"lines":{"text":"before\\n"},"line_number":1}}',
        '{"type":"match","data":{"path":{"text":"app.log"},"lines":{"text":"ERROR here\\n"},"line_number":2}}',
        '{"type":"context","data":{"path":{"text":"app.log"},"lines":{"text":"after\\n"},"line_number":3}}',
        '{"type":"end","data":{"path":{"text":"app.log"},"binary_offset":null,"stats":{"matches":1}}}',
    ])

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result),
    ):
        result = backend.search("app.log", "ERROR", config=config)

    assert len(result.matches) == 3
    assert result.total_matches == 1
    assert result.total_files == 1
    assert result.matched_file_paths == ["app.log"]
    assert result.match_counts_by_file == {"app.log": 1}


def test_should_forward_rg_config_override_flags():
    backend = RipgrepBackend()
    config = SearchConfig(
        ignore=True,
        messages=True,
        require_git=True,
        no_hidden=True,
        pcre2_unicode=True,
    )

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path="test.log", pattern="ERROR", config=config, json_mode=False
        )

    for flag in (
        "--ignore",
        "--messages",
        "--require-git",
        "--no-hidden",
        "--pcre2-unicode",
    ):
        assert flag in cmd


def test_should_forward_rg_inverse_config_override_flags():
    backend = RipgrepBackend()
    config = SearchConfig(
        no_auto_hybrid_regex=True,
        no_pcre2_unicode=True,
        no_text=True,
        no_binary=True,
        no_follow=True,
        no_glob_case_insensitive=True,
        no_ignore_file_case_insensitive=True,
        ignore_dot=True,
        ignore_exclude=True,
        ignore_files=True,
        ignore_global=True,
        ignore_messages=True,
        ignore_parent=True,
        ignore_vcs=True,
        no_one_file_system=True,
        no_block_buffered=True,
        no_byte_offset=True,
        no_column=True,
        no_crlf=True,
        no_encoding=True,
        no_fixed_strings=True,
        no_invert_match=True,
        no_mmap=True,
        no_multiline=True,
        no_multiline_dotall=True,
        no_pcre2=True,
        no_pre=True,
        no_search_zip=True,
        no_context_separator=True,
        no_include_zero=True,
        no_line_buffered=True,
        no_max_columns_preview=True,
        no_trim=True,
        no_json=True,
        no_stats=True,
    )

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path="test.log", pattern="ERROR", config=config, json_mode=False
        )

    for flag in (
        "--no-auto-hybrid-regex",
        "--no-pcre2-unicode",
        "--no-text",
        "--no-binary",
        "--no-follow",
        "--no-glob-case-insensitive",
        "--no-ignore-file-case-insensitive",
        "--ignore-dot",
        "--ignore-exclude",
        "--ignore-files",
        "--ignore-global",
        "--ignore-messages",
        "--ignore-parent",
        "--ignore-vcs",
        "--no-one-file-system",
        "--no-block-buffered",
        "--no-byte-offset",
        "--no-column",
        "--no-crlf",
        "--no-encoding",
        "--no-fixed-strings",
        "--no-invert-match",
        "--no-mmap",
        "--no-multiline",
        "--no-multiline-dotall",
        "--no-pcre2",
        "--no-pre",
        "--no-search-zip",
        "--no-context-separator",
        "--no-include-zero",
        "--no-line-buffered",
        "--no-max-columns-preview",
        "--no-trim",
        "--no-json",
        "--no-stats",
    ):
        assert flag in cmd


def test_should_forward_pattern_file_without_treating_path_as_regex():
    backend = RipgrepBackend()
    config = SearchConfig(file_patterns=[r"C:\Users\example\patterns.txt"])

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(file_path="test.log", pattern="", config=config, json_mode=False)

    assert cmd[-4:] == ["--file", r"C:\Users\example\patterns.txt", "--", "test.log"]
    assert "-e" not in cmd


def test_should_forward_no_line_number_for_plain_text_output():
    backend = RipgrepBackend()
    config = SearchConfig(line_number=False)

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path="test.log", pattern="ERROR", config=config, json_mode=False
        )

    assert "--no-line-number" in cmd
    assert "--line-number" not in cmd


def test_should_forward_advertised_ignore_and_config_flags():
    backend = RipgrepBackend()
    config = SearchConfig(
        ignore_file=[".custom-ignore", ".repo-ignore"],
        ignore_file_case_insensitive=True,
        max_depth=2,
        no_ignore_dot=True,
        no_ignore_exclude=True,
        no_ignore_files=True,
        no_ignore_global=True,
        no_ignore_parent=True,
        no_ignore_vcs=True,
        no_require_git=True,
        one_file_system=True,
        type_not=["python"],
        type_add=["logs:*.log"],
        type_clear="web",
        no_config=True,
    )

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""
    mock_result.stderr = ""

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        backend.search("test.log", "ERROR", config=config)

    cmd = run.call_args[0][0]
    for flag in (
        "--ignore-file",
        "--ignore-file-case-insensitive",
        "--max-depth",
        "--no-ignore-dot",
        "--no-ignore-exclude",
        "--no-ignore-files",
        "--no-ignore-global",
        "--no-ignore-parent",
        "--no-ignore-vcs",
        "--no-require-git",
        "--one-file-system",
        "-T",
        "--type-add",
        "--type-clear",
        "--no-config",
    ):
        assert flag in cmd
    assert cmd.count("--ignore-file") == 2
    assert ["--max-depth", "2"] == cmd[cmd.index("--max-depth") :][:2]
    assert ["-T", "python"] == cmd[cmd.index("-T") :][:2]
    assert ["--type-add", "logs:*.log"] == cmd[cmd.index("--type-add") :][:2]
    assert ["--type-clear", "web"] == cmd[cmd.index("--type-clear") :][:2]


def test_should_forward_glob_flags():
    backend = RipgrepBackend()
    config = SearchConfig(glob=["*.log", "!*.tmp"])

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""
    mock_result.stderr = ""

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        backend.search("test.log", "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert cmd.count("-g") == 2
    assert "*.log" in cmd
    assert "!*.tmp" in cmd


def test_files_mode_builds_rg_files_command_without_search_pattern():
    backend = RipgrepBackend()
    config = SearchConfig(
        list_files=True,
        glob=["*.py"],
        hidden=True,
        null=True,
        sort_by="path",
    )

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=[".", "./src"],
            pattern="SHOULD_NOT_BE_USED",
            config=config,
            json_mode=False,
        )

    assert "--files" in cmd
    assert "--hidden" in cmd
    assert "-0" in cmd
    assert ["-g", "*.py"] == cmd[cmd.index("-g") :][:2]
    assert ["--sort", "path"] == cmd[cmd.index("--sort") :][:2]
    assert cmd[cmd.index("--files") + 1 :] == ["--", ".", "./src"]
    assert "SHOULD_NOT_BE_USED" not in cmd


def test_should_separate_dash_prefixed_paths_with_end_of_options():
    """A search target beginning with '-' must follow a '--' separator so ripgrep
    treats it as a path, not a flag (audit B4/#8)."""
    backend = RipgrepBackend()

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path=["-foo.txt", "--no-ignore"],
            pattern="ERROR",
            config=SearchConfig(),
            json_mode=False,
        )

    assert "--" in cmd
    sep = cmd.index("--")
    # Every positional path comes after the separator.
    assert cmd[sep + 1 :] == ["-foo.txt", "--no-ignore"]
    # The separator comes after the pattern.
    assert cmd.index("ERROR") < sep


def test_should_separate_single_dash_path_with_end_of_options():
    backend = RipgrepBackend()

    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(
            file_path="-weird-name",
            pattern="ERROR",
            config=SearchConfig(),
            json_mode=False,
        )

    assert cmd[-2:] == ["--", "-weird-name"]


def test_should_raise_on_rg_fatal_error():
    backend = RipgrepBackend()

    mock_result = MagicMock()
    mock_result.returncode = 2
    mock_result.stdout = ""
    mock_result.stderr = "regex parse error"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result),
    ):
        with pytest.raises(RuntimeError, match="exit code 2"):
            backend.search("test.log", "(")


def test_should_raise_backend_execution_error_on_rg_fatal_exit_code():
    """audit #79: a fatal rg exit code previously raised a bare RuntimeError, which is
    invisible to a caller's `except BackendExecutionError` handler (e.g. main.py's
    per-file CPU-fallback retry, cli/main.py:6756-6761) -- it fell into the broad
    `except Exception` there instead and crashed the whole search. It must raise
    BackendExecutionError (still a RuntimeError, so broader `except RuntimeError`/
    `except Exception` handlers keep working)."""
    from tensor_grep.backends.base import BackendExecutionError

    backend = RipgrepBackend()

    mock_result = MagicMock()
    mock_result.returncode = 2
    mock_result.stdout = ""
    mock_result.stderr = "regex parse error"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result),
    ):
        with pytest.raises(BackendExecutionError):
            backend.search("test.log", "(")


def test_should_raise_backend_execution_error_on_unexpected_subprocess_failure():
    """audit #79: an unexpected exception from run_subprocess (e.g. an OSError launching
    rg) fell into search()'s broad `except Exception` and was re-raised as a bare
    RuntimeError. It must now be BackendExecutionError so the CLI's per-file loop retries
    on the CPU backend instead of crashing with an uncaught traceback (audit B2/I1)."""
    from tensor_grep.backends.base import BackendExecutionError

    backend = RipgrepBackend()

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess",
            side_effect=OSError("boom"),
        ),
    ):
        with pytest.raises(BackendExecutionError):
            backend.search("test.log", "ERROR")


def test_should_raise_backend_execution_error_when_rg_binary_missing():
    """audit #79: _build_cmd's missing-binary guard raised a bare RuntimeError. Any
    direct caller of search()/search_passthrough() that skips the is_available() gate
    must see BackendExecutionError, per the Backend Fail-Closed Contract (base.py)."""
    from tensor_grep.backends.base import BackendExecutionError

    backend = RipgrepBackend()
    with patch.object(backend, "_get_binary_name", return_value=None):
        with pytest.raises(BackendExecutionError):
            backend._build_cmd(
                file_path="test.log", pattern="ERROR", config=SearchConfig(), json_mode=True
            )


def test_count_with_filename_single_file_parses_path_prefixed_output():
    """Audit HIGH: a single-file ``--count -H`` makes rg emit ``path:count``, but the
    count parser only path-split on the list/dir heuristic (ignoring ``with_filename``),
    so ``int('test.log:3')`` raised and the line was silently dropped -> false 0 matches.
    """
    backend = RipgrepBackend()
    config = SearchConfig(count=True, with_filename=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stdout = "test.log\x003\n"
    mock_result.stderr = ""

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result),
    ):
        result = backend.search("test.log", "ERROR", config=config)

    assert result.total_matches == 3
    assert result.total_files == 1
    assert result.match_counts_by_file == {"test.log": 3}


def test_count_single_file_without_filename_parses_bare_count():
    """Regression guard: the common single-file bare-count path must keep parsing."""
    backend = RipgrepBackend()
    config = SearchConfig(count=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stdout = "test.log\x005\n"
    mock_result.stderr = ""

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result),
    ):
        result = backend.search("test.log", "ERROR", config=config)

    assert result.total_matches == 5


@pytest.mark.skipif(
    os.name == "nt", reason="Windows filesystem decoding does not preserve arbitrary raw bytes"
)
def test_null_count_preserves_path_bytes_and_only_strips_count_field():
    """NUL-delimited path records may contain whitespace, CR/LF, and undecodable bytes."""
    import os

    backend = RipgrepBackend()
    config = SearchConfig(count=True, null=True)
    raw_path = b"  leading and trailing  \r\nline-\xff"

    total, files, paths, counts = backend._parse_count_stdout(
        raw_path + b"\0 2 \n", config, ["one", "two"]
    )

    expected = os.fsdecode(raw_path)
    assert (total, files) == (2, 1)
    assert paths == [expected]
    assert counts == {expected: 2}


def test_null_count_without_path_prefix_keeps_bare_count():
    backend = RipgrepBackend()
    total, files, paths, counts = backend._parse_count_stdout(
        b"2\n", SearchConfig(count=True, null=True), "single.txt"
    )
    assert (total, files) == (2, 1)
    assert paths == ["single.txt"]
    assert counts == {"single.txt": 2}


def test_count_parser_preserves_leading_space_in_prefixed_path() -> None:
    backend = RipgrepBackend()
    config = SearchConfig(count=True, with_filename=True)

    total, files, paths, counts = backend._parse_count_stdout(
        b" leading name:2\n", config, ["one", "two"]
    )

    assert (total, files) == (2, 1)
    assert paths == [" leading name"]
    assert counts == {" leading name": 2}


def test_should_forward_sort_flags_in_json_mode():
    """Audit MED: --sort/--sortr/--sort-files change RESULT ORDER and rg honors them with
    --json, but they were gated behind `not json_mode` — and search() always uses json_mode,
    so the requested ordering was silently dropped."""
    backend = RipgrepBackend()
    config = SearchConfig(sort_by="path")

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""
    mock_result.stderr = ""

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        backend.search("test.log", "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--sort" in cmd and "path" in cmd


def test_empty_file_path_list_returns_empty_not_cwd_scan():
    """Audit MED: an explicitly-empty file_path list means 'no candidate files'. Without a
    guard, _append_search_paths no-ops and rg runs with zero path args -> a full recursive
    CWD scan (scope-widening footgun), instead of an empty search."""
    backend = RipgrepBackend()

    with patch("tensor_grep.backends.ripgrep_backend.run_subprocess") as run:
        result = backend.search([], "ERROR", config=SearchConfig())

    run.assert_not_called()  # no path-less rg command emitted
    assert result.total_matches == 0
    assert result.total_files == 0


def test_passthrough_should_forward_count_flag_and_exit_code():
    backend = RipgrepBackend()
    config = SearchConfig(count=True, no_ignore=True)

    mock_result = MagicMock()
    mock_result.returncode = 0

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        exit_code = backend.search_passthrough(["bench_data"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "-c" in cmd
    assert "--no-ignore" in cmd
    assert exit_code == 0


def test_passthrough_should_forward_editor_output_flags():
    backend = RipgrepBackend()
    config = SearchConfig(
        block_buffered=True,
        byte_offset=True,
        column=True,
        colors=["match:fg:red"],
        context_separator="@@",
        field_context_separator="~",
        field_match_separator="|",
        heading=False,
        include_zero=True,
        line_buffered=True,
        max_columns=120,
        max_columns_preview=True,
        path_separator="/",
        sort_files=True,
        trim=True,
        vimgrep=True,
    )

    mock_result = MagicMock()
    mock_result.returncode = 0

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        exit_code = backend.search_passthrough(["src"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--block-buffered" in cmd
    assert "-b" in cmd
    assert "--column" in cmd
    assert ["--colors", "match:fg:red"] == cmd[cmd.index("--colors") :][:2]
    assert ["--context-separator", "@@"] == cmd[cmd.index("--context-separator") :][:2]
    assert ["--field-context-separator", "~"] == cmd[cmd.index("--field-context-separator") :][:2]
    assert ["--field-match-separator", "|"] == cmd[cmd.index("--field-match-separator") :][:2]
    assert "--no-heading" in cmd
    assert "--include-zero" in cmd
    assert "--line-buffered" in cmd
    assert ["--max-columns", "120"] == cmd[cmd.index("--max-columns") :][:2]
    assert "--max-columns-preview" in cmd
    assert ["--path-separator", "/"] == cmd[cmd.index("--path-separator") :][:2]
    assert "--sort-files" in cmd
    assert "--trim" in cmd
    assert "--vimgrep" in cmd
    assert exit_code == 0


def test_passthrough_should_forward_multiline_flags():
    backend = RipgrepBackend()
    config = SearchConfig(multiline=True, multiline_dotall=True)

    mock_result = MagicMock()
    mock_result.returncode = 0

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        exit_code = backend.search_passthrough(
            ["src"], r"create_invoice[\s\S]*return", config=config
        )

    cmd = run.call_args[0][0]
    assert "--multiline" in cmd
    assert "--multiline-dotall" in cmd
    assert exit_code == 0


def test_passthrough_should_forward_advertised_regex_mode_flags():
    backend = RipgrepBackend()
    config = SearchConfig(auto_hybrid_regex=True, unicode=True)

    mock_result = MagicMock()
    mock_result.returncode = 0

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        exit_code = backend.search_passthrough(["src"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--auto-hybrid-regex" in cmd
    assert "--unicode" in cmd
    assert exit_code == 0


def test_passthrough_should_forward_passthru_flag():
    backend = RipgrepBackend()
    config = SearchConfig(passthru=True)

    mock_result = MagicMock()
    mock_result.returncode = 0

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        exit_code = backend.search_passthrough(["src"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--passthru" in cmd
    assert exit_code == 0


def test_search_should_emit_runtime_routing_metadata():
    backend = RipgrepBackend()

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = (
        '{"type":"match","data":{"path":{"text":"a.log"},"lines":{"text":"ERROR one\\n"},'
        '"line_number":2}}\n'
    )

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result),
    ):
        result = backend.search("a.log", "ERROR", config=SearchConfig())

    assert result.total_matches == 1
    assert result.routing_backend == "RipgrepBackend"
    assert result.routing_reason == "rg_json"
    assert result.routing_distributed is False
    assert result.routing_worker_count == 1


def test_search_should_keep_line_numbers_in_json_mode():
    backend = RipgrepBackend()
    config = SearchConfig(line_number=False)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = (
        '{"type":"match","data":{"path":{"text":"a.log"},"lines":{"text":"ERROR one\\n"},'
        '"line_number":2}}\n'
    )

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        result = backend.search("a.log", "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--json" in cmd
    assert "--no-line-number" not in cmd
    assert result.matches[0].line_number == 2


def test_search_should_parse_plain_count_output_without_json():
    backend = RipgrepBackend()
    config = SearchConfig(count=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = "a.log\x002\nb.log\x001\n"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        result = backend.search(["a.log", "b.log"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--json" not in cmd
    assert "-c" in cmd
    assert result.total_matches == 3
    assert result.total_files == 2
    assert result.matched_file_paths == ["a.log", "b.log"]
    assert result.match_counts_by_file == {"a.log": 2, "b.log": 1}
    assert result.routing_backend == "RipgrepBackend"
    assert result.routing_reason == "rg_count"


def test_search_should_parse_plain_count_matches_output_without_json():
    backend = RipgrepBackend()
    config = SearchConfig(count_matches=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = "a.log\x004\n"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        result = backend.search("a.log", "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--json" not in cmd
    assert "--count-matches" in cmd
    assert result.total_matches == 4
    assert result.total_files == 1
    assert result.matched_file_paths == ["a.log"]
    assert result.match_counts_by_file == {"a.log": 4}
    assert result.routing_backend == "RipgrepBackend"
    assert result.routing_reason == "rg_count_matches"


def test_search_should_parse_nul_count_output_without_json():
    backend = RipgrepBackend()
    config = SearchConfig(count=True, null=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = "C:\\repo\\a.log\x004\nC:\\repo\\b.log\x000\n"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        result = backend.search(["C:\\repo\\a.log", "C:\\repo\\b.log"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "-0" in cmd
    assert "-c" in cmd
    assert result.matched_file_paths == ["C:\\repo\\a.log"]
    assert result.match_counts_by_file == {"C:\\repo\\a.log": 4}
    assert result.total_files == 1
    assert result.total_matches == 4


def test_search_should_parse_files_with_matches_without_json():
    backend = RipgrepBackend()
    config = SearchConfig(files_with_matches=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = "a.log\0b.log\0"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        result = backend.search(["a.log", "b.log"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "--json" not in cmd
    assert "--files-with-matches" in cmd
    assert result.matches == []
    assert result.matched_file_paths == ["a.log", "b.log"]
    assert result.total_files == 2
    assert result.total_matches == 2
    assert result.routing_backend == "RipgrepBackend"
    assert result.routing_reason == "rg_files_with_matches"


def test_search_should_parse_nul_files_with_matches_without_json():
    backend = RipgrepBackend()
    config = SearchConfig(files_with_matches=True, null=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = "a.log\0b.log\0"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        result = backend.search(["a.log", "b.log"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "-0" in cmd
    assert "--files-with-matches" in cmd
    assert result.matched_file_paths == ["a.log", "b.log"]
    assert result.match_counts_by_file == {"a.log": 1, "b.log": 1}


def test_search_should_parse_files_with_matches_from_count_without_rg_list_flag():
    backend = RipgrepBackend()
    config = SearchConfig(count=True, files_with_matches=True)

    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = ""
    mock_result.stdout = "a.log\x004\nb.log\x000\n"

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        result = backend.search(["a.log", "b.log"], "ERROR", config=config)

    cmd = run.call_args[0][0]
    assert "-c" in cmd
    assert "--files-with-matches" not in cmd
    assert result.matched_file_paths == ["a.log"]
    assert result.match_counts_by_file == {"a.log": 4}
    assert result.total_files == 1
    assert result.total_matches == 4


# --- PR-A slice: non-UTF-8 lines.bytes decoding + -u/-uu/-uuu forwarding ---

import base64 as _b64  # noqa: E402

from tensor_grep.backends.ripgrep_backend import _decode_rg_field  # noqa: E402


def test_decode_rg_field_passthrough_text():
    assert _decode_rg_field({"text": "hello"}) == "hello"


def test_decode_rg_field_base64_bytes():
    assert _decode_rg_field({"bytes": _b64.b64encode(b"foo").decode()}) == "foo"


def test_decode_rg_field_lossy_on_non_utf8_bytes():
    out = _decode_rg_field({"bytes": _b64.b64encode(b"foo\xff\xfe").decode()})
    assert out.startswith("foo")  # U+FFFD replacement for the invalid tail, never raises


def test_decode_rg_field_fail_closed_on_garbage():
    assert _decode_rg_field(None) == ""
    assert _decode_rg_field({}) == ""
    assert _decode_rg_field({"bytes": "@@@not-base64@@@"}) == ""


def test_ripgrep_backend_decodes_non_utf8_lines_bytes(monkeypatch):
    # Deterministic: feed a synthetic rg --json record whose match content is `lines.bytes`
    # (base64) exactly as rg emits for a non-UTF-8 file. Mocked (not a real rg run) so the
    # test can't depend on rg's version-specific binary/non-UTF-8 handling on CI.
    import base64 as _b64
    import json as _json
    from types import SimpleNamespace

    import tensor_grep.backends.ripgrep_backend as rb

    record = {
        "type": "match",
        "data": {
            "path": {"text": "/repo/binary.bin"},
            "lines": {"bytes": _b64.b64encode(b"foo \xff\xfe bar\n").decode()},
            "line_number": 3,
        },
    }
    fake = SimpleNamespace(returncode=0, stdout=_json.dumps(record) + "\n", stderr="")
    monkeypatch.setattr(rb, "run_subprocess", lambda *a, **k: fake)
    # CI has no real rg binary; stub the resolver (the fake name is never executed because
    # run_subprocess is mocked) so this stays a pure parser test.
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")

    result = RipgrepBackend().search("/repo/binary.bin", "foo", SearchConfig())
    assert result.total_matches == 1
    # TODAY (pre-fix): matches[0].text == "" (phantom empty match); after: real decoded text.
    assert result.matches[0].text != ""
    assert "foo" in result.matches[0].text
    assert result.matches[0].line_number == 3


@pytest.mark.parametrize("record_type", ["match", "context"])
def test_ripgrep_json_path_bytes_are_filesystem_decoded(record_type: str) -> None:
    import base64
    import json

    raw_path = b"src/a.py"
    record = {
        "type": record_type,
        "data": {
            "path": {"bytes": base64.b64encode(raw_path).decode("ascii")},
            "lines": {"bytes": base64.b64encode(b"line\xff\n").decode("ascii")},
            "line_number": 1,
            "submatches": [],
        },
    }

    matches, paths, counts, total = RipgrepBackend._parse_ndjson_matches(
        json.dumps(record) + "\n", "repo-directory"
    )

    assert total == (1 if record_type == "match" else 0)
    assert matches[0].file == os.fsdecode(raw_path)
    assert matches[0].text == "line\ufffd"
    assert os.fsencode(matches[0].file) == raw_path
    if record_type == "match":
        assert paths == [os.fsdecode(raw_path)]
        assert counts == {os.fsdecode(raw_path): 1}
    else:
        assert paths == []
        assert counts == {}


@pytest.mark.skipif(os.name == "nt", reason="POSIX permits creating names with invalid UTF-8 bytes")
def test_ripgrep_json_path_surrogate_round_trips_to_existing_posix_file(tmp_path: Path) -> None:
    import base64
    import json

    raw_name = b"name-\xff.py"
    raw_path = os.fsencode(tmp_path) + b"/" + raw_name
    created = True
    try:
        with open(raw_path, "wb") as stream:
            stream.write(b"line\xff\n")
    except OSError as exc:
        if exc.errno != errno.EILSEQ:
            raise
        created = False  # APFS refuses non-UTF-8 names; the parse round trip still holds
    record = {
        "type": "match",
        "data": {
            "path": {"bytes": base64.b64encode(raw_name).decode("ascii")},
            "lines": {"bytes": base64.b64encode(b"line\xff\n").decode("ascii")},
            "line_number": 1,
            "submatches": [],
        },
    }

    matches, _paths, _counts, _total = RipgrepBackend._parse_ndjson_matches(
        json.dumps(record) + "\n", str(tmp_path)
    )

    assert os.fsencode(matches[0].file) == raw_name
    if created:
        assert (tmp_path / matches[0].file).is_file()


def test_build_cmd_forwards_unrestricted_levels():
    backend = RipgrepBackend()
    with patch.object(backend, "_get_binary_name", return_value="rg"):
        for level, flag in ((1, "-u"), (2, "-uu"), (3, "-uuu")):
            cmd = backend._build_cmd(
                file_path="x", pattern="p", config=SearchConfig(unrestricted=level), json_mode=False
            )
            assert flag in cmd, f"level {level} should forward {flag}"
        cmd0 = backend._build_cmd(
            file_path="x", pattern="p", config=SearchConfig(unrestricted=0), json_mode=False
        )
        assert not any(tok in ("-u", "-uu", "-uuu") for tok in cmd0)  # default: no -u forwarded


@pytest.mark.parametrize("method", ["search", "files_with_matches", "counts"])
@pytest.mark.parametrize("returncode", [0, 1, 2, -9, -15, 3])
@pytest.mark.parametrize("has_stdout", [False, True])
def test_ripgrep_execution_paths_classify_exit_codes_and_signals(
    method: str, returncode: int, has_stdout: bool
) -> None:
    from types import SimpleNamespace

    from tensor_grep.backends.base import BackendExecutionError

    backend = RipgrepBackend()
    if method == "search":
        config = SearchConfig()
        stdout = (
            b'{"type":"match","data":{"path":{"text":"a.log"},"lines":{"text":"ERROR\\n"},"line_number":1}}\n'
            if has_stdout
            else b""
        )
    elif method == "files_with_matches":
        config = SearchConfig(files_with_matches=True)
        stdout = b"a.log\0" if has_stdout else b""
    else:
        config = SearchConfig(count=True)
        stdout = b"a.log\x002\n" if has_stdout else b""

    fake_result = SimpleNamespace(
        returncode=returncode,
        stdout=stdout,
        stderr=b"permission denied" if returncode != 0 else b"",
    )

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=fake_result),
    ):
        if returncode in (-9, -15, 3) or (returncode == 2 and not has_stdout):
            with pytest.raises(BackendExecutionError) as exc_info:
                backend.search("a.log", "ERROR", config=config)
            message = str(exc_info.value)
            assert "rg failed with exit code " in message
            if returncode < 0:
                assert f"terminated by signal {-returncode}" in message
        elif returncode == 2 and has_stdout:
            result = backend.search("a.log", "ERROR", config=config)
            assert result.result_incomplete is True
            assert result.incomplete_reason_class == "unreadable_path"
        else:
            result = backend.search("a.log", "ERROR", config=config)
            assert result.result_incomplete is False
