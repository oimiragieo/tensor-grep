from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from tensor_grep.backends.ast_wrapper_backend import (
    _MAX_COMMAND_LINE_CHARS,
    AstGrepWrapperBackend,
)
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.core.config import SearchConfig


def _make_match_payload(file_path: str, line: int = 0, text: str = "def target(): pass") -> dict:
    return {
        "file": file_path,
        "text": text,
        "range": {
            "start": {"line": line, "column": 0},
            "end": {"line": line, "column": len(text)},
            "byteOffset": {"start": 0, "end": len(text)},
        },
    }


def _long_paths(
    count: int, *, prefix: str = "C:\\repo\\deeply\\nested\\workspace\\module_"
) -> list[str]:
    return [
        f"{prefix}{idx:04d}\\subpackage\\component_{idx:04d}_implementation.py"
        for idx in range(count)
    ]


def test_search_many_batches_large_path_lists_under_command_line_budget() -> None:
    backend = AstGrepWrapperBackend()
    backend._resolved_binary_name = "C:\\tools\\ast-grep.exe"

    # ~500 paths * ~85 chars each > 42,000 chars (well past Windows' 32,767-char limit).
    paths = _long_paths(500)
    assert len(subprocess.list2cmdline(paths)) > 35_000

    # Add a duplicate of path[0] at the end to verify cross-batch deduplication.
    all_paths = [*paths, paths[0]]
    seen_commands: list[list[str]] = []

    def fake_run(
        cmd: list[str],
        *,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen_commands.append(cmd)
        assert input_text is None
        assert "--" in cmd
        sentinel_idx = cmd.index("--")
        batch_paths = cmd[sentinel_idx + 1 :]
        assert batch_paths
        assert len(subprocess.list2cmdline(cmd)) <= _MAX_COMMAND_LINE_CHARS
        payload = [
            _make_match_payload(path, line=0, text="def target(): pass")
            for path in batch_paths
            if path in {paths[0], paths[250], paths[499]}
        ]
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(payload),
            stderr="",
        )

    with patch.object(backend, "_run_ast_grep_command", side_effect=fake_run):
        result = backend.search_many(
            all_paths,
            "def $NAME(): $$$",
            config=SearchConfig(lang="python"),
        )

    assert len(seen_commands) >= 2
    covered_paths = [path for cmd in seen_commands for path in cmd[cmd.index("--") + 1 :]]
    assert covered_paths == all_paths
    assert result.total_matches == 3
    assert result.total_files == 3
    assert result.matched_file_paths == [paths[0], paths[250], paths[499]]
    assert [m.file for m in result.matches] == [paths[0], paths[250], paths[499]]
    assert result.result_incomplete is False


def test_search_many_single_batch_makes_exactly_one_invocation() -> None:
    backend = AstGrepWrapperBackend()
    backend._resolved_binary_name = "C:\\tools\\ast-grep.exe"
    paths = ["src/a.py", "src/b.py", "src/c.py"]
    seen_commands: list[list[str]] = []

    def fake_run(
        cmd: list[str],
        *,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen_commands.append(cmd)
        payload = [_make_match_payload("src/b.py", line=3, text="def foo(): pass")]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    with patch.object(backend, "_run_ast_grep_command", side_effect=fake_run):
        result = backend.search_many(
            paths,
            "def $NAME(): $$$",
            config=SearchConfig(lang="python"),
        )

    assert len(seen_commands) == 1
    assert seen_commands[0][-4:] == ["--", "src/a.py", "src/b.py", "src/c.py"]
    assert result.total_matches == 1
    assert result.total_files == 1
    assert result.matched_file_paths == ["src/b.py"]


def test_search_many_fails_closed_when_any_batch_exits_nonzero() -> None:
    backend = AstGrepWrapperBackend()
    backend._resolved_binary_name = "C:\\tools\\ast-grep.exe"
    paths = _long_paths(500)
    call_count = 0

    def fake_run(
        cmd: list[str],
        *,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            batch_paths = cmd[cmd.index("--") + 1 :]
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps([_make_match_payload(batch_paths[0])]),
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd,
            2,
            stdout="",
            stderr="fatal: invalid rule configuration",
        )

    with (
        patch.object(backend, "_run_ast_grep_command", side_effect=fake_run),
        pytest.raises(BackendExecutionError, match="exit code 2"),
    ):
        backend.search_many(paths, "def $NAME(): $$$", config=SearchConfig(lang="python"))

    assert call_count == 2


def test_search_many_propagates_partial_scan_warning_across_batches() -> None:
    backend = AstGrepWrapperBackend()
    backend._resolved_binary_name = "C:\\tools\\ast-grep.exe"
    paths = _long_paths(500)
    call_count = 0

    def fake_run(
        cmd: list[str],
        *,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        call_count += 1
        batch_paths = cmd[cmd.index("--") + 1 :]
        if call_count == 2:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps([_make_match_payload(batch_paths[0])]),
                stderr="Permission denied (os error 13)",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    with patch.object(backend, "_run_ast_grep_command", side_effect=fake_run):
        result = backend.search_many(paths, "def $NAME(): $$$", config=SearchConfig(lang="python"))

    assert call_count >= 2
    assert result.total_matches == 1
    assert result.result_incomplete is True
    assert result.incomplete_reason_class == "unreadable_path"


def test_search_many_multiline_pattern_reuses_inline_rule_across_batches() -> None:
    backend = AstGrepWrapperBackend()
    backend._resolved_binary_name = "C:\\tools\\ast-grep.exe"
    paths = _long_paths(500)
    seen_rule_files: list[str] = []

    def fake_run(
        cmd: list[str],
        *,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert len(subprocess.list2cmdline(cmd)) <= _MAX_COMMAND_LINE_CHARS
        rule_idx = cmd.index("--rule")
        seen_rule_files.append(cmd[rule_idx + 1])
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    with patch.object(backend, "_run_ast_grep_command", side_effect=fake_run):
        result = backend.search_many(
            paths,
            "def $NAME():\n    return $VAL",
            config=SearchConfig(lang="python"),
        )

    assert len(seen_rule_files) >= 2
    assert len(set(seen_rule_files)) == 1
    assert result.total_matches == 0


def test_batch_file_paths_accounts_for_utf16_surrogates_and_rejects_oversized() -> None:
    from tensor_grep.backends.ast_wrapper_backend import (
        _batch_file_paths,
        _utf16_command_line_units,
    )

    base_cmd = ["ast-grep", "run", "--"]
    # Supplementary Unicode characters take 2 UTF-16 code units each.
    emoji_paths = [f"p/{'😀' * 20}_{i}.py" for i in range(6)]
    batches = _batch_file_paths(base_cmd, emoji_paths, max_command_chars=120)
    assert len(batches) >= 2
    for batch in batches:
        assert _utf16_command_line_units([*base_cmd, *batch]) <= 120

    with pytest.raises(BackendExecutionError, match="UTF-16 code-unit limit"):
        _batch_file_paths(base_cmd, ["x" * 200], max_command_chars=120)

    with pytest.raises(BackendExecutionError, match="base command exceeds"):
        _batch_file_paths(["ast-grep", "x" * 200], [], max_command_chars=120)


def test_search_many_enforces_max_count_across_batches() -> None:
    backend = AstGrepWrapperBackend()
    backend._resolved_binary_name = "C:\\tools\\ast-grep.exe"
    paths = _long_paths(500)

    def fake_run(
        cmd: list[str],
        *,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        batch_paths = cmd[cmd.index("--") + 1 :]
        payload = [_make_match_payload(p, line=1) for p in batch_paths[:2]]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    with patch.object(backend, "_run_ast_grep_command", side_effect=fake_run):
        result = backend.search_many(
            paths, "def $NAME(): $$$", config=SearchConfig(lang="python", max_count=3)
        )

    assert result.total_matches == 3
    assert len(result.matches) == 3
