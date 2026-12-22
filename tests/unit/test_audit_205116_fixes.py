from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.rust_backend import _native_unsupported_reason
from tensor_grep.cli.agent_installer import _update_toml_codex
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import BackendExecutionError
from tensor_grep.io.directory_scanner import DirectoryScanner


def test_rust_native_unsupported_reason_blocks_ignore_file() -> None:
    cfg = SearchConfig(ignore_file=["custom.ignore"], no_ignore_files=False)
    assert _native_unsupported_reason("needle", cfg, []) == "ignore file (--ignore-file)"

    disabled_cfg = SearchConfig(ignore_file=["custom.ignore"], no_ignore_files=True)
    assert _native_unsupported_reason("needle", disabled_cfg, []) is None


def test_scanner_ignore_file_has_lower_precedence_than_discovered_ignore(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "keep.log").write_text("needle\n", encoding="utf-8")
    (root / "drop.log").write_text("needle\n", encoding="utf-8")
    (root / ".ignore").write_text("!keep.log\n", encoding="utf-8")
    ig = tmp_path / "explicit.ignore"
    ig.write_text("*.log\n", encoding="utf-8")

    files = sorted(
        Path(p).name for p in DirectoryScanner(SearchConfig(ignore_file=[str(ig)])).walk(str(root))
    )
    assert files == ["keep.log"]


def test_scanner_multiple_ignore_files_later_overrides_earlier(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "keep.log").write_text("needle\n", encoding="utf-8")
    (root / "drop.log").write_text("needle\n", encoding="utf-8")
    ig1 = tmp_path / "first.ignore"
    ig2 = tmp_path / "second.ignore"
    ig1.write_text("*.log\n", encoding="utf-8")
    ig2.write_text("!keep.log\n", encoding="utf-8")

    files = sorted(
        Path(p).name
        for p in DirectoryScanner(SearchConfig(ignore_file=[str(ig1), str(ig2)])).walk(str(root))
    )
    assert files == ["keep.log"]


def test_scanner_ignore_file_anchored_to_cwd_not_search_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    sub = tmp_path / "d" / "sub"
    sub.mkdir(parents=True)
    (sub / "x.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "d" / "keep.txt").write_text("needle\n", encoding="utf-8")
    ig = tmp_path / "cwd.ignore"
    ig.write_text("d/sub/\n", encoding="utf-8")

    files = sorted(
        Path(p).name for p in DirectoryScanner(SearchConfig(ignore_file=[str(ig)])).walk("d")
    )
    assert files == ["keep.txt"]


def test_large_stdin_pattern_file_json_search_avoids_winerror_206(
    tmp_path: Path, monkeypatch
) -> None:
    from tensor_grep.core.result import MatchLine, SearchResult

    target = tmp_path / "haystack.txt"
    target.write_text("alpha\npattern_005999\nomega\n", encoding="utf-8", newline="\n")

    patterns = "\n".join(f"pattern_{i:06d}" for i in range(6000)) + "\n"
    captured_tmp_paths: list[Path] = []

    def _fake_search(self, paths, pattern, config=None):
        assert config is not None
        assert config.regexp is None
        assert config.file_patterns and len(config.file_patterns) == 1
        tmp_pat_path = Path(config.file_patterns[0])
        assert tmp_pat_path.exists()
        assert len(tmp_pat_path.read_text(encoding="utf-8").splitlines()) == 6000
        captured_tmp_paths.append(tmp_pat_path)
        return SearchResult(
            matches=[MatchLine(line_number=2, text="pattern_005999", file=str(target))],
            total_files=1,
            total_matches=1,
            routing_backend="RipgrepBackend",
        )

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: True)
    monkeypatch.setattr(RipgrepBackend, "search", _fake_search)

    runner = CliRunner()
    result = runner.invoke(app, ["search", "--json", "-f", "-", str(tmp_path)], input=patterns)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["total_matches"] == 1
    assert payload["matches"][0]["text"] == "pattern_005999"
    assert len(captured_tmp_paths) == 1
    assert not captured_tmp_paths[0].exists()


def test_update_toml_codex_handles_utf8_bom(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_bytes(b'\xef\xbb\xbf[mcp_servers.tensor_grep]\ncommand = "tg"\nargs = ["mcp"]\n')

    removed = _update_toml_codex(config, add_entry=False, home_dir=tmp_path)
    assert removed is True
    assert "tensor_grep" not in config.read_text(encoding="utf-8")

    config.write_bytes(b'\xef\xbb\xbfmodel = "gpt-5"\n')
    added = _update_toml_codex(config, add_entry=True, home_dir=tmp_path)
    assert added is True
    text = config.read_text(encoding="utf-8")
    assert 'model = "gpt-5"' in text
    assert "[mcp_servers.tensor_grep]" in text


def test_stdin_pattern_file_cleans_up_and_preserves_backend_error(
    tmp_path: Path, monkeypatch
) -> None:
    target = tmp_path / "haystack.txt"
    target.write_text("alpha\n", encoding="utf-8", newline="\n")
    patterns = "\n".join(f"pattern_{i:06d}" for i in range(6000)) + "\n"
    captured_tmp_paths: list[Path] = []

    def _fail_search(self, paths, pattern, config=None):
        assert config is not None and config.file_patterns
        tmp_pat_path = Path(config.file_patterns[0])
        assert tmp_pat_path.exists()
        captured_tmp_paths.append(tmp_pat_path)
        raise BackendExecutionError("ripgrep boom")

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: True)
    monkeypatch.setattr(RipgrepBackend, "search", _fail_search)

    runner = CliRunner()
    result = runner.invoke(app, ["search", "--json", "-f", "-", str(tmp_path)], input=patterns)
    assert result.exit_code != 0
    assert len(captured_tmp_paths) == 1
    assert not captured_tmp_paths[0].exists()
    assert not isinstance(result.exception, UnboundLocalError)
    assert "UnboundLocalError" not in result.output
    assert "ripgrep boom" in result.output


def test_scanner_ignore_file_outside_cwd_skips_rooted_pattern_but_applies_unrooted(
    tmp_path: Path, monkeypatch
) -> None:
    cwd_dir = tmp_path / "cwd"
    sibling_dir = tmp_path / "sibling"
    cwd_dir.mkdir()
    sibling_dir.mkdir()
    monkeypatch.chdir(cwd_dir)

    (sibling_dir / "keep.txt").write_text("needle\n", encoding="utf-8")
    (sibling_dir / "drop.log").write_text("needle\n", encoding="utf-8")
    ig = cwd_dir / "cwd.ignore"
    ig.write_text("/keep.txt\n*.log\n", encoding="utf-8")

    files = sorted(
        Path(p).name
        for p in DirectoryScanner(SearchConfig(ignore_file=[str(ig)])).walk(str(sibling_dir))
    )
    assert files == ["keep.txt"]
