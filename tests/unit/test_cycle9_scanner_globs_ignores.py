from __future__ import annotations

import json
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import mcp_server
from tensor_grep.cli.main import app
from tensor_grep.cli.mcp.query import _apply_scanner_truncation_to_result, _build_scan_limit_payload
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import ConfigurationError
from tensor_grep.core.result import SearchResult
from tensor_grep.io.directory_scanner import DirectoryScanner, format_scanner_incompleteness


class TestCycle9RipgrepGlobs:
    @pytest.mark.parametrize(
        ("glob", "expected"),
        [("#secret", {"#secret"}), ("!#secret", {"keep.txt"})],
    )
    def test_leading_hash_glob_is_literal(
        self, tmp_path: Path, glob: str, expected: set[str]
    ) -> None:
        (tmp_path / "#secret").write_text("secret\n", encoding="utf-8")
        (tmp_path / "keep.txt").write_text("keep\n", encoding="utf-8")

        files = {
            Path(p).name for p in DirectoryScanner(SearchConfig(glob=[glob])).walk(str(tmp_path))
        }
        assert files == expected

    def test_star_does_not_cross_directory_boundary(self, tmp_path: Path) -> None:
        (tmp_path / "cli" / "mcp").mkdir(parents=True)
        main_py = tmp_path / "cli" / "main.py"
        query_py = tmp_path / "cli" / "mcp" / "query.py"
        main_py.write_text("def tg_search():\n    pass\n", encoding="utf-8")
        query_py.write_text("def tg_search():\n    pass\n", encoding="utf-8")

        scanner = DirectoryScanner(SearchConfig(glob=["cli/*.py"]))
        rel_files = {Path(p).relative_to(tmp_path).as_posix() for p in scanner.walk(str(tmp_path))}
        assert rel_files == {"cli/main.py"}

        star_only = DirectoryScanner(SearchConfig(glob=["cli/*"]))
        assert {
            Path(p).relative_to(tmp_path).as_posix() for p in star_only.walk(str(tmp_path))
        } == {"cli/main.py"}

        neg_star = DirectoryScanner(SearchConfig(glob=["!cli/*"]))
        assert {
            Path(p).relative_to(tmp_path).as_posix() for p in neg_star.walk(str(tmp_path))
        } == set()

    def test_brace_expansion_include_negate_nested_empty_and_escaped(self, tmp_path: Path) -> None:
        (tmp_path / "core").mkdir()
        (tmp_path / "src" / "a").mkdir(parents=True)
        files_to_create = [
            "core/config.py",
            "core/result.py",
            "core/other.py",
            "src/a/x.py",
            "src/a/y.py",
            "src/b.py",
            "a.py",
            "ab.py",
            "{x}",
            "a,b.py",
            "c.py",
        ]
        for rel in files_to_create:
            (tmp_path / rel).write_text("x\n", encoding="utf-8")

        inc = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=["core/{config,result}.py"])).walk(
                str(tmp_path)
            )
        }
        assert inc == {"core/config.py", "core/result.py"}

        exc = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=["!core/{config,result}.py"])).walk(
                str(tmp_path)
            )
        }
        assert "core/config.py" not in exc
        assert "core/result.py" not in exc
        assert "core/other.py" in exc

        nested = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=["src/{a/{x,y},b}.py"])).walk(str(tmp_path))
        }
        assert nested == {"src/a/x.py", "src/a/y.py", "src/b.py"}

        empty_branch = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=["a{,b}.py"])).walk(str(tmp_path))
        }
        assert empty_branch == {"a.py", "ab.py"}

        escaped_brace = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=[r"\{x\}"])).walk(str(tmp_path))
        }
        assert escaped_brace == {"{x}"}

        escaped_comma = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=[r"{a\,b,c}.py"])).walk(str(tmp_path))
        }
        assert escaped_comma == {"a,b.py", "c.py"}

    def test_brace_alternative_bang_is_literal(self, tmp_path: Path) -> None:
        for name in ("README.md", "other.txt"):
            (tmp_path / name).write_text("x\n", encoding="utf-8")

        files = {
            Path(p).name
            for p in DirectoryScanner(SearchConfig(glob=["{*,!README.md}"])).walk(str(tmp_path))
        }
        assert files == {"README.md", "other.txt"}

    @pytest.mark.parametrize(
        ("glob", "expected"),
        [
            ("[{].txt", {"{.txt"}),
            ("[{}].txt", {"{.txt", "}.txt"}),
            ("{a,b}[{}].txt", {"a{.txt", "a}.txt", "b{.txt", "b}.txt"}),
        ],
    )
    def test_braces_in_character_class_remain_literal(
        self, tmp_path: Path, glob: str, expected: set[str]
    ) -> None:
        for name in ("{.txt", "}.txt", "a{.txt", "a}.txt", "b{.txt", "b}.txt"):
            (tmp_path / name).write_text("x\n", encoding="utf-8")

        files = {
            Path(p).name for p in DirectoryScanner(SearchConfig(glob=[glob])).walk(str(tmp_path))
        }
        assert files == expected

    def test_all_empty_brace_alternatives_match_nothing(self, tmp_path: Path) -> None:
        (tmp_path / "README.md").write_text("x\n", encoding="utf-8")

        files = list(DirectoryScanner(SearchConfig(glob=["{,}"])).walk(str(tmp_path)))
        assert files == []

    @pytest.mark.parametrize(
        "bad_glob",
        [
            "core/{config.py",
            "core/config.py}",
            "{a,b}" * 10,
        ],
    )
    def test_invalid_brace_globs_raise_configuration_error_and_cli_exits_2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_glob: str
    ) -> None:
        (tmp_path / "keep.py").write_text("needle\n", encoding="utf-8")

        with pytest.raises(ConfigurationError):
            list(DirectoryScanner(SearchConfig(glob=[bad_glob])).walk(str(tmp_path / "missing")))

        monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
        res = CliRunner().invoke(
            app,
            ["search", "--json", "--force-cpu", "-g", bad_glob, "needle", str(tmp_path)],
        )
        assert res.exit_code == 2, res.output
        payload = json.loads(res.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "configuration_error"

    def test_deeply_nested_braces_raise_configuration_error(self, tmp_path: Path) -> None:
        nested_glob = "{" * 600 + "a" + "}" * 600
        with pytest.raises(ConfigurationError, match="Glob brace nesting exceeds limit"):
            list(DirectoryScanner(SearchConfig(glob=[nested_glob])).walk(str(tmp_path)))

    def test_globs_are_case_sensitive_by_default_even_on_windows(self, tmp_path: Path) -> None:
        (tmp_path / "core").mkdir()
        result_py = tmp_path / "core" / "result.py"
        result_py.write_text("x\n", encoding="utf-8")

        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            sensitive = list(
                DirectoryScanner(SearchConfig(glob=["core/RESULT.py"])).walk(str(tmp_path))
            )
            insensitive = list(
                DirectoryScanner(
                    SearchConfig(glob=["core/RESULT.py"], glob_case_insensitive=True)
                ).walk(str(tmp_path))
            )

        assert sensitive == []
        assert [Path(p).relative_to(tmp_path).as_posix() for p in insensitive] == ["core/result.py"]

    def test_relative_root_prefix_globs_and_negative_max_depth(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cli_dir = tmp_path / "src" / "tensor_grep" / "cli"
        mcp_dir = cli_dir / "mcp"
        mcp_dir.mkdir(parents=True)
        (cli_dir / "main.py").write_text("def tg_search():\n    pass\n", encoding="utf-8")
        (mcp_dir / "query.py").write_text("def tg_search():\n    pass\n", encoding="utf-8")

        monkeypatch.chdir(tmp_path)
        scanner = DirectoryScanner(SearchConfig(glob=["src/tensor_grep/cli/*.py"]))
        matched = [Path(p).as_posix() for p in scanner.walk("src/tensor_grep")]
        assert matched == ["src/tensor_grep/cli/main.py"]

        single_file_match = [
            Path(p).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=["src/tensor_grep/cli/*.py"])).walk(
                "src/tensor_grep/cli/main.py"
            )
        ]
        assert single_file_match == ["src/tensor_grep/cli/main.py"]

        abs_root_match = [
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=["src/tensor_grep/cli/*.py"])).walk(
                str(tmp_path / "src" / "tensor_grep")
            )
        ]
        assert abs_root_match == ["src/tensor_grep/cli/main.py"]

        abs_single_file_match = [
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=["src/tensor_grep/cli/*.py"])).walk(
                str(tmp_path / "src" / "tensor_grep" / "cli" / "main.py")
            )
        ]
        assert abs_single_file_match == ["src/tensor_grep/cli/main.py"]

        abs_full_pattern = (tmp_path / "src" / "tensor_grep" / "cli" / "*.py").as_posix()
        monkeypatch.chdir(tmp_path.parent)
        abs_full_root_match = [
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=[abs_full_pattern])).walk(
                str(tmp_path / "src" / "tensor_grep")
            )
        ]
        assert abs_full_root_match == ["src/tensor_grep/cli/main.py"]

        abs_full_single_match = [
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(glob=[abs_full_pattern])).walk(
                str(tmp_path / "src" / "tensor_grep" / "cli" / "main.py")
            )
        ]
        assert abs_full_single_match == ["src/tensor_grep/cli/main.py"]

        with pytest.raises(ConfigurationError):
            list(DirectoryScanner(SearchConfig(max_depth=-1)).walk("src/tensor_grep"))

    def test_dotfile_globs_preserve_leading_dot(self, tmp_path: Path) -> None:
        (tmp_path / ".hidden").mkdir()
        (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (tmp_path / ".hidden" / ".keep").write_text("ok\n", encoding="utf-8")
        (tmp_path / "env").write_text("plain\n", encoding="utf-8")

        dot_env = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(hidden=True, glob=[".env"])).walk(str(tmp_path))
        }
        assert dot_env == {".env"}

        hidden_keep = {
            Path(p).relative_to(tmp_path).as_posix()
            for p in DirectoryScanner(SearchConfig(hidden=True, glob=[".hidden/.keep"])).walk(
                str(tmp_path)
            )
        }
        assert hidden_keep == {".hidden/.keep"}

        scanner = DirectoryScanner(SearchConfig(hidden=True, glob=[".env"]))
        assert scanner._should_include_file(tmp_path / ".env", Path("./.env")) is True
        assert scanner._should_include_file(tmp_path / "env", Path("./env")) is False


class TestCycle9IgnoreSourcesAndPrecedence:
    @pytest.mark.parametrize(
        ("ancestor_source", "nested_source"),
        [(".rgignore", ".ignore"), (".ignore", ".gitignore")],
    )
    def test_ancestor_higher_priority_reinclude_outweighs_nested_ignore(
        self, tmp_path: Path, ancestor_source: str, nested_source: str
    ) -> None:
        (tmp_path / ancestor_source).write_text("!a.txt\n", encoding="utf-8")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / nested_source).write_text("a.txt\n", encoding="utf-8")
        (tmp_path / "sub" / "a.txt").write_text("x\n", encoding="utf-8")

        files = {
            Path(p).relative_to(tmp_path).as_posix() for p in DirectoryScanner().walk(str(tmp_path))
        }
        assert files == {"sub/a.txt"}

    def test_ignore_reinclude_overrides_gitignore(self, tmp_path: Path) -> None:
        (tmp_path / ".ignore").write_text("!a.txt\n", encoding="utf-8")
        (tmp_path / ".gitignore").write_text("a.txt\n", encoding="utf-8")
        (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")

        files = {Path(p).name for p in DirectoryScanner(SearchConfig()).walk(str(tmp_path))}
        assert files == {"a.txt"}

    @pytest.mark.parametrize("ignore_filename", [".ignore", ".rgignore"])
    def test_dot_ignore_and_rgignore_hide_matching_files(
        self, tmp_path: Path, ignore_filename: str
    ) -> None:
        (tmp_path / ignore_filename).write_text("excluded.py\n", encoding="utf-8")
        (tmp_path / "excluded.py").write_text("needle\n", encoding="utf-8")
        (tmp_path / "keep.py").write_text("needle\n", encoding="utf-8")

        files = {Path(p).name for p in DirectoryScanner(SearchConfig()).walk(str(tmp_path))}
        assert files == {"keep.py"}

    def test_ignore_precedence_and_independent_no_ignore_flags(self, tmp_path: Path) -> None:
        (tmp_path / ".gitignore").write_text("a.txt\nb.txt\nc.txt\n", encoding="utf-8")
        (tmp_path / ".ignore").write_text("!a.txt\n!c.txt\nd.txt\n", encoding="utf-8")
        (tmp_path / ".rgignore").write_text("a.txt\n!b.txt\n!d.txt\n", encoding="utf-8")
        for name in ("a.txt", "b.txt", "c.txt", "d.txt", "e.txt"):
            (tmp_path / name).write_text("x\n", encoding="utf-8")

        default_files = {Path(p).name for p in DirectoryScanner(SearchConfig()).walk(str(tmp_path))}
        assert default_files == {"b.txt", "c.txt", "d.txt", "e.txt"}

        no_dot = {
            Path(p).name
            for p in DirectoryScanner(SearchConfig(no_ignore_dot=True)).walk(str(tmp_path))
        }
        assert no_dot == {"d.txt", "e.txt"}

        no_vcs = {
            Path(p).name
            for p in DirectoryScanner(SearchConfig(no_ignore_vcs=True)).walk(str(tmp_path))
        }
        assert no_vcs == {"b.txt", "c.txt", "d.txt", "e.txt"}

        for cfg in (
            SearchConfig(no_ignore=True),
            SearchConfig(no_ignore_files=True),
            SearchConfig(unrestricted=1),
        ):
            all_files = {Path(p).name for p in DirectoryScanner(cfg).walk(str(tmp_path))}
            assert all_files == {"a.txt", "b.txt", "c.txt", "d.txt", "e.txt"}

    @pytest.mark.parametrize("ignore_filename", [".gitignore", ".ignore", ".rgignore"])
    def test_byte_cap_applies_to_all_ignore_sources_and_drops_partial_final_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignore_filename: str
    ) -> None:
        # 5-byte cap cuts "*.logger\n" down to "*.log" without a newline: must drop the
        # incomplete fragment instead of matching "*.log".
        (tmp_path / ignore_filename).write_text("*.logger\n", encoding="utf-8")
        (tmp_path / "app.log").write_text("needle\n", encoding="utf-8")
        (tmp_path / "keep.py").write_text("needle\n", encoding="utf-8")
        monkeypatch.setenv("TG_GITIGNORE_MAX_BYTES", "5")

        scanner = DirectoryScanner(SearchConfig())
        names = {Path(p).name for p in scanner.walk(str(tmp_path))}
        assert names == {"app.log", "keep.py"}
        assert scanner.gitignore_truncated is True

        # When a complete line precedes the truncated final line, only the complete line applies.
        (tmp_path / ignore_filename).write_text("drop.txt\n*.logger\n", encoding="utf-8")
        (tmp_path / "drop.txt").write_text("needle\n", encoding="utf-8")
        monkeypatch.setenv("TG_GITIGNORE_MAX_BYTES", "14")
        scanner_two = DirectoryScanner(SearchConfig())
        names_two = {Path(p).name for p in scanner_two.walk(str(tmp_path))}
        assert names_two == {"app.log", "keep.py"}
        assert scanner_two.gitignore_truncated is True


class TestCycle9IgnoreTruncationCompleteness:
    @pytest.mark.parametrize("ignore_filename", [".gitignore", ".ignore", ".rgignore"])
    def test_cli_and_formatter_disclose_truncated_ignore_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignore_filename: str
    ) -> None:
        (tmp_path / ignore_filename).write_text("*.log\n*.tmp\n", encoding="utf-8")
        (tmp_path / "keep.py").write_text("needle\n", encoding="utf-8")
        monkeypatch.setenv("TG_GITIGNORE_MAX_BYTES", "5")

        scanner = DirectoryScanner(SearchConfig())
        list(scanner.walk(str(tmp_path)))
        disclosure = format_scanner_incompleteness(scanner)
        assert disclosure is not None
        reason_class, reason = disclosure
        assert reason_class == "scan_limit"
        assert "TG_GITIGNORE_MAX_BYTES" in reason

        monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
        cit_res = CliRunner().invoke(
            app,
            [
                "search",
                "--json",
                "--citations",
                "--force-cpu",
                "-g",
                "keep.py",
                "needle",
                str(tmp_path),
            ],
        )
        assert cit_res.exit_code == 2, cit_res.output
        cit_payload = json.loads(cit_res.stdout)
        assert cit_payload["result_incomplete"] is True
        assert "TG_GITIGNORE_MAX_BYTES" in cit_payload["incomplete_reason"]

        json_res = CliRunner().invoke(
            app,
            [
                "search",
                "--json",
                "--force-cpu",
                "-g",
                "keep.py",
                "needle",
                str(tmp_path),
            ],
        )
        assert json_res.exit_code == 2, json_res.output
        json_payload = json.loads(json_res.stdout)
        assert json_payload["result_incomplete"] is True
        assert json_payload["incomplete_reason_class"] == "scan_limit"
        assert "TG_GITIGNORE_MAX_BYTES" in json_payload["incomplete_reason"]

    def test_mcp_search_and_tg_query_disclose_truncated_ignore_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".gitignore").write_text("*.log\n*.tmp\n", encoding="utf-8")
        (tmp_path / "keep.py").write_text("needle\n", encoding="utf-8")
        monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
        monkeypatch.setenv("TG_GITIGNORE_MAX_BYTES", "5")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            lambda _self: False,
        )

        search_payload = json.loads(
            mcp_server.tg_search("needle", path=str(tmp_path), structured_json=True)
        )
        assert search_payload["scan_limit"]["possibly_truncated"] is True
        assert search_payload["scan_limit"]["truncation_cause"] == "scan_limit"
        assert search_payload["scan_limit"]["budget_remediable"] is True
        assert search_payload["scan_limit"]["gitignore_truncated"] is True
        assert search_payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
        assert search_payload["result_incomplete"] is True
        assert search_payload["incomplete_reason_class"] == "scan_limit"
        assert "TG_GITIGNORE_MAX_BYTES" in search_payload["incomplete_reason"]

        query_payload = json.loads(
            mcp_server.tg_query(action="text", pattern="needle", path=str(tmp_path))
        )
        assert query_payload["scan_limit"]["possibly_truncated"] is True
        assert query_payload["scan_limit"]["truncation_cause"] == "scan_limit"
        assert query_payload["scan_limit"]["budget_remediable"] is True
        assert query_payload["scan_limit"]["gitignore_truncated"] is True
        assert query_payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
        assert query_payload["result_incomplete"] is True
        assert query_payload["incomplete_reason_class"] == "scan_limit"
        assert "TG_GITIGNORE_MAX_BYTES" in query_payload["incomplete_reason"]

    def test_unreadable_path_outranks_gitignore_truncated_in_cli_and_mcp(self) -> None:
        scanner = SimpleNamespace(
            scan_truncated=False,
            scan_truncation_cause=None,
            unreadable_path_count=2,
            unreadable_path_sample=["denied_dir"],
            max_scan_entries=200_000,
            gitignore_max_bytes=5,
            gitignore_truncated=True,
        )
        disclosure = format_scanner_incompleteness(scanner)
        assert disclosure is not None
        assert disclosure[0] == "unreadable_path"
        assert "TG_GITIGNORE_MAX_BYTES" in disclosure[1]

        payload, scan_capped, scanner_truncated = _build_scan_limit_payload(
            scanner,
            normalized_max_repo_files=100,
            files_scanned=3,
            scan_capped=False,
        )
        assert scan_capped is True
        assert scanner_truncated is True
        assert payload["truncation_cause"] == "unreadable_path"
        assert payload["budget_remediable"] is False

        result = SearchResult(matches=[], total_files=0, total_matches=0)
        _apply_scanner_truncation_to_result(
            result,
            payload,
            scanner_truncated=scanner_truncated,
            surface_label="Directory scan",
        )
        assert result.result_incomplete is True
        assert result.incomplete_reason_class == "unreadable_path"
        assert "TG_GITIGNORE_MAX_BYTES" in (result.incomplete_reason or "")

    def test_mcp_scan_limit_reports_both_truncation_sources(self) -> None:
        scanner = SimpleNamespace(
            scan_truncated=True,
            scan_truncation_cause="max-scan-entries",
            gitignore_truncated=True,
        )
        payload, scan_capped, scanner_truncated = _build_scan_limit_payload(
            scanner,
            normalized_max_repo_files=100,
            files_scanned=3,
            scan_capped=False,
        )
        assert scan_capped is True
        assert scanner_truncated is True
        assert payload["gitignore_truncated"] is True
        assert payload["entry_limit_truncated"] is True

    def test_contract_pins_bare_scan_truncated_weird_cause_and_magicmock_safety(self) -> None:
        attributeless = SimpleNamespace()
        with pytest.raises(AttributeError, match="scan_truncated"):
            format_scanner_incompleteness(attributeless)

        weird = SimpleNamespace(
            scan_truncated=True,
            scan_truncation_cause="future_unknown_cause",
            unreadable_path_count=0,
            unreadable_path_sample=[],
            max_scan_entries=200_000,
        )
        with pytest.raises(AssertionError, match="future_unknown_cause"):
            format_scanner_incompleteness(weird)

        mock_scanner = MagicMock()
        mock_scanner.scan_truncated = False
        mock_scanner.unreadable_path_count = 0
        assert format_scanner_incompleteness(mock_scanner) is None

        payload, scan_capped, scanner_truncated = _build_scan_limit_payload(
            mock_scanner,
            normalized_max_repo_files=100,
            files_scanned=1,
            scan_capped=False,
        )
        assert scan_capped is False
        assert scanner_truncated is False
        assert payload["possibly_truncated"] is False
        assert "truncation_cause" not in payload
