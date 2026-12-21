from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import citations
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import SearchResult
from tensor_grep.io.directory_scanner import DirectoryScanner


class TestH1StatsDisabledForInternalCollectors:
    def test_files_with_matches_disables_stats_flag(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("hello\n", encoding="utf-8")
        backend = RipgrepBackend()
        captured_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            captured_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, b"", b"")

        with (
            patch.object(backend, "_get_binary_name", return_value="rg"),
            patch("tensor_grep.backends.ripgrep_backend.run_subprocess", side_effect=fake_run),
        ):
            result = backend.search(
                str(target),
                "NO_MATCH",
                config=SearchConfig(files_with_matches=True, stats=True),
            )

        assert captured_cmds
        assert "--stats" not in captured_cmds[0]
        assert result.matched_file_paths == []
        assert result.total_files == 0
        assert result.total_matches == 0

    def test_count_mode_disables_stats_flag(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("hello\n", encoding="utf-8")
        backend = RipgrepBackend()
        captured_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            captured_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, b"", b"")

        with (
            patch.object(backend, "_get_binary_name", return_value="rg"),
            patch("tensor_grep.backends.ripgrep_backend.run_subprocess", side_effect=fake_run),
        ):
            result = backend.search(
                str(target),
                "NO_MATCH",
                config=SearchConfig(count=True, stats=True),
            )

        assert captured_cmds
        assert "--stats" not in captured_cmds[0]
        assert result.total_files == 0
        assert result.total_matches == 0


class TestH2NoJsonDoesNotBreakInternalProtocol:
    def test_build_cmd_omits_no_json_in_json_mode(self) -> None:
        backend = RipgrepBackend()
        with patch.object(backend, "_get_binary_name", return_value="rg"):
            cmd = backend._build_cmd(
                file_path="a.txt",
                pattern="needle",
                config=SearchConfig(no_json=True),
                json_mode=True,
            )
        assert "--json" in cmd
        assert "--no-json" not in cmd

    def test_build_cmd_forwards_no_json_in_passthrough_mode(self) -> None:
        backend = RipgrepBackend()
        with patch.object(backend, "_get_binary_name", return_value="rg"):
            cmd = backend._build_cmd(
                file_path="a.txt",
                pattern="needle",
                config=SearchConfig(no_json=True),
                json_mode=False,
            )
        assert "--no-json" in cmd


class TestM1OverlappingOperandDedup:
    def test_ndjson_deduplicates_overlapping_records_and_preserves_hardlinks(
        self, tmp_path: Path
    ) -> None:
        sub = tmp_path / "pkg"
        sub.mkdir()
        src = sub / "csv_fmt.py"
        src.write_text("class CsvFormatter:\n    pass\n", encoding="utf-8")
        hardlink = sub / "csv_fmt_link.py"
        try:
            os.link(src, hardlink)
        except OSError:
            hardlink = None

        rec_src = json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(src)},
                "lines": {"text": "class CsvFormatter:\n"},
                "line_number": 1,
                "absolute_offset": 0,
                "submatches": [{"match": {"text": "class CsvFormatter"}, "start": 0, "end": 18}],
            },
        })
        rec_src_dup = json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(sub / "." / "csv_fmt.py")},
                "lines": {"text": "class CsvFormatter:\n"},
                "line_number": 1,
                "absolute_offset": 0,
                "submatches": [{"match": {"text": "class CsvFormatter"}, "start": 0, "end": 18}],
            },
        })
        records = [rec_src, rec_src_dup]
        if hardlink is not None:
            records.append(
                json.dumps({
                    "type": "match",
                    "data": {
                        "path": {"text": str(hardlink)},
                        "lines": {"text": "class CsvFormatter:\n"},
                        "line_number": 1,
                        "absolute_offset": 0,
                        "submatches": [
                            {"match": {"text": "class CsvFormatter"}, "start": 0, "end": 18}
                        ],
                    },
                })
            )

        matches, files, counts, total = RipgrepBackend._parse_ndjson_matches(
            "\n".join(records), [str(sub), str(src)]
        )
        expected = 2 if hardlink is not None else 1
        assert total == expected
        assert len(matches) == expected
        assert len(files) == expected
        assert len(counts) == expected

    def test_count_stdout_deduplicates_overlapping_file_identities(self, tmp_path: Path) -> None:
        sub = tmp_path / "pkg"
        sub.mkdir()
        src = sub / "csv_fmt.py"
        src.write_text("class CsvFormatter:\n", encoding="utf-8")
        dup = str(sub / "." / "csv_fmt.py")

        raw = f"{src}\x001\n{dup}\x001\n".encode()
        cfg = SearchConfig(count_matches=True, with_filename=True, null=True)
        total_matches, total_files, files, counts = RipgrepBackend()._parse_count_stdout(
            raw, cfg, [str(sub), str(src)]
        )
        assert total_matches == 1
        assert total_files == 1
        assert len(files) == 1
        assert len(counts) == 1


class TestM2CitationsHonorRgExitZero:
    def test_emit_search_citations_returns_zero_when_rg_exit_zero_is_true(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        result = SearchResult(matches=[], total_files=0, total_matches=0, rg_exit_zero=True)
        code = citations.emit_search_citations(result, [tmp_path], json_output=True)
        capsys.readouterr()
        assert code == 0

    def test_emit_search_citations_returns_one_when_empty_and_not_rg_exit_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        result = SearchResult(matches=[], total_files=0, total_matches=0, rg_exit_zero=False)
        code = citations.emit_search_citations(result, [tmp_path], json_output=True)
        capsys.readouterr()
        assert code == 1


class TestM3HiddenFilesAndExplicitGlobs:
    def test_unrestricted_double_u_includes_hidden_files(self, tmp_path: Path) -> None:
        (tmp_path / ".secret").write_text("x\n", encoding="utf-8")
        (tmp_path / "visible.txt").write_text("y\n", encoding="utf-8")
        scanner = DirectoryScanner(SearchConfig(unrestricted=2))
        found = {Path(p).name for p in scanner.walk(str(tmp_path))}
        assert ".secret" in found
        assert "visible.txt" in found

    def test_explicit_dotfile_glob_includes_target_without_leaking_hidden_dirs(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".gitignore").write_text("*.log\n", encoding="utf-8")
        (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
        hidden_dir = tmp_path / ".hidden_dir"
        hidden_dir.mkdir()
        (hidden_dir / "nested.py").write_text("x = 1\n", encoding="utf-8")
        (tmp_path / "main.py").write_text("y = 2\n", encoding="utf-8")

        scanner = DirectoryScanner(SearchConfig(glob=[".gitignore", "*.py"]))
        found = {Path(p).relative_to(tmp_path).as_posix() for p in scanner.walk(str(tmp_path))}
        assert ".gitignore" in found
        assert "main.py" in found
        assert ".env" not in found
        assert ".hidden_dir/nested.py" not in found

    def test_case_insensitive_dotfile_glob_admits_lowercase_dotfile(self, tmp_path: Path) -> None:
        (tmp_path / ".gitignore").write_text("*.log\n", encoding="utf-8")
        (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")

        scanner = DirectoryScanner(SearchConfig(glob=[".GITIGNORE"], glob_case_insensitive=True))
        found = {Path(p).relative_to(tmp_path).as_posix() for p in scanner.walk(str(tmp_path))}
        assert ".gitignore" in found
        assert ".env" not in found


class TestM4IgnoreFileRespectedByScanner:
    def test_ignore_file_excludes_matching_paths_even_with_no_ignore(self, tmp_path: Path) -> None:
        (tmp_path / "keep.txt").write_text("ok\n", encoding="utf-8")
        (tmp_path / "skip.tmp").write_text("no\n", encoding="utf-8")
        ignore_file = tmp_path / "custom.ignore"
        ignore_file.write_text("*.tmp\n", encoding="utf-8")

        scanner = DirectoryScanner(SearchConfig(no_ignore=True, ignore_file=[str(ignore_file)]))
        found = {Path(p).name for p in scanner.walk(str(tmp_path))}
        assert "keep.txt" in found
        assert "skip.tmp" not in found
        assert not scanner.scan_truncated

    def test_missing_ignore_file_flags_scan_incomplete(self, tmp_path: Path) -> None:
        (tmp_path / "keep.txt").write_text("ok\n", encoding="utf-8")
        missing = tmp_path / "does-not-exist.ignore"

        scanner = DirectoryScanner(SearchConfig(ignore_file=[str(missing)]))
        _ = list(scanner.walk(str(tmp_path)))
        assert scanner.scan_truncated
        assert scanner.scan_truncation_cause == "unreadable_path"

    def test_no_ignore_files_disables_explicit_ignore_file(self, tmp_path: Path) -> None:
        (tmp_path / "keep.txt").write_text("ok\n", encoding="utf-8")
        (tmp_path / "skip.tmp").write_text("no\n", encoding="utf-8")
        ignore_file = tmp_path / "custom.ignore"
        ignore_file.write_text("*.tmp\n", encoding="utf-8")

        scanner = DirectoryScanner(
            SearchConfig(no_ignore_files=True, ignore_file=[str(ignore_file)])
        )
        found = {Path(p).name for p in scanner.walk(str(tmp_path))}
        assert "keep.txt" in found
        assert "skip.tmp" in found
        assert not scanner.scan_truncated


class TestM5FollowSymlinksWithCycleDetection:
    def test_follow_symlinks_includes_linked_file_and_handles_dir_cycle(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        target = outside / "linked.txt"
        target.write_text("hi\n", encoding="utf-8")

        file_link = root / "link.txt"
        dir_link = root / "loop"
        try:
            os.symlink(target, file_link)
            os.symlink(root, dir_link, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        default_found = {Path(p).name for p in DirectoryScanner(SearchConfig()).walk(str(root))}
        assert "link.txt" not in default_found

        follow_found = {
            Path(p).relative_to(root).as_posix()
            for p in DirectoryScanner(SearchConfig(follow=True)).walk(str(root))
        }
        assert "link.txt" in follow_found

    def test_follow_symlinks_traverses_two_aliases_and_stops_ancestor_cycle(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "inside.txt").write_text("shared\n", encoding="utf-8")

        alias1 = root / "alias1"
        alias2 = root / "alias2"
        cycle = shared / "cycle_to_root"
        try:
            os.symlink(shared, alias1, target_is_directory=True)
            os.symlink(shared, alias2, target_is_directory=True)
            os.symlink(root, cycle, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        found = {
            Path(p).relative_to(root).as_posix()
            for p in DirectoryScanner(SearchConfig(follow=True)).walk(str(root))
        }
        assert "alias1/inside.txt" in found
        assert "alias2/inside.txt" in found
        assert all("cycle_to_root" not in p for p in found)
