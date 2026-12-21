from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app
from tensor_grep.cli.routers.search_helpers import (
    _candidate_file_identity,
    _collect_candidate_files,
)
from tensor_grep.io.directory_scanner import DirectoryScanner, format_scanner_incompleteness

runner = CliRunner()


def test_h1_files_without_match_no_double_complement(tmp_path: Path) -> None:
    matched = tmp_path / "matched.txt"
    unmatched = tmp_path / "unmatched.txt"
    matched.write_text("needle here\n", encoding="utf-8")
    unmatched.write_text("haystack only\n", encoding="utf-8")

    # Single matching file -> empty stdout, exit 1
    res_match = runner.invoke(
        app, ["search", "--cpu", "--files-without-match", "needle", str(matched)]
    )
    assert res_match.exit_code == 1, res_match.output
    assert res_match.stdout.strip() == ""

    # Single non-matching file -> file path, exit 0
    res_nomatch = runner.invoke(
        app, ["search", "--cpu", "--files-without-match", "NOMATCH_XYZ", str(matched)]
    )
    assert res_nomatch.exit_code == 0, res_nomatch.output
    assert res_nomatch.stdout.strip() == str(matched)

    # Mixed directory -> only unmatched file
    res_dir = runner.invoke(
        app, ["search", "--cpu", "--files-without-match", "needle", str(tmp_path)]
    )
    assert res_dir.exit_code == 0, res_dir.output
    lines = [line.strip() for line in res_dir.stdout.splitlines() if line.strip()]
    assert lines == [str(unmatched)]


def test_h2_files_mode_missing_root_exits_2_with_stderr(tmp_path: Path) -> None:
    existing = tmp_path / "exists.txt"
    existing.write_text("ok\n", encoding="utf-8")
    missing = tmp_path / "nonexistent_test_987543"

    # Mixed existing + missing -> exit 2 + stderr message
    res_mixed = runner.invoke(app, ["search", "--cpu", "--files", str(existing), str(missing)])
    assert res_mixed.exit_code == 2, res_mixed.output
    assert "unreadable path" in res_mixed.stderr or "does not exist" in res_mixed.stderr

    # Solo missing -> exit 2 + stderr message
    res_solo = runner.invoke(app, ["search", "--cpu", "--files", str(missing)])
    assert res_solo.exit_code == 2, res_solo.output
    assert "unreadable path" in res_solo.stderr or "does not exist" in res_solo.stderr

    # Direct DirectoryScanner walk records missing root as unreadable_path
    scanner = DirectoryScanner()
    assert list(scanner.walk(str(missing))) == []
    disclosure = format_scanner_incompleteness(scanner)
    assert disclosure is not None
    assert disclosure[0] == "unreadable_path"


def test_m1_files_with_matches_and_only_matching_preserves_matches(tmp_path: Path) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha needle beta\n", encoding="utf-8")

    res = runner.invoke(app, ["search", "--cpu", "-l", "-o", "needle", str(target)])
    assert res.exit_code == 0, res.output
    assert res.stdout.strip() == str(target)


def test_m2_max_filesize_applied_to_files_and_files_without_match(tmp_path: Path) -> None:
    small = tmp_path / "small.txt"
    large = tmp_path / "large.txt"
    small.write_bytes(b"a")
    large.write_bytes(b"x" * 20)

    res_files = runner.invoke(
        app, ["search", "--cpu", "--files", "--max-filesize", "1", str(tmp_path)]
    )
    assert res_files.exit_code == 0, res_files.output
    assert [line.strip() for line in res_files.stdout.splitlines() if line.strip()] == [str(small)]

    res_files_zero = runner.invoke(
        app, ["search", "--cpu", "--files", "--max-filesize", "0", str(tmp_path)]
    )
    assert res_files_zero.exit_code == 0, res_files_zero.output
    got_zero = {line.strip() for line in res_files_zero.stdout.splitlines() if line.strip()}
    assert got_zero == {str(small), str(large)}

    res_l_cap = runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--files-without-match",
            "--max-filesize",
            "1",
            "NOMATCH",
            str(tmp_path),
        ],
    )
    assert res_l_cap.exit_code == 0, res_l_cap.output
    assert [line.strip() for line in res_l_cap.stdout.splitlines() if line.strip()] == [str(small)]

    res_l_cap_zero = runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--files-without-match",
            "--max-filesize",
            "0",
            "NOMATCH",
            str(tmp_path),
        ],
    )
    assert res_l_cap_zero.exit_code == 0, res_l_cap_zero.output
    got_l_zero = {line.strip() for line in res_l_cap_zero.stdout.splitlines() if line.strip()}
    assert got_l_zero == {str(small), str(large)}


def test_m3_collect_candidate_files_and_search_dedup_equivalent_paths(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    target = tmp_path / "README.md"
    target.write_text("tensor-grep test line\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    alt_spellings = [
        "README.md",
        str(target),
        os.path.join(".", "README.md"),
    ]
    if (tmp_path / "readme.md").exists():
        alt_spellings.append("readme.md")

    scanner = DirectoryScanner()
    ordered, seen = _collect_candidate_files(scanner, alt_spellings)
    assert ordered == ["README.md"]
    assert seen == {"README.md"}

    # Missing paths normalize to absolute case-folded spelling without raising
    missing_id = _candidate_file_identity("missing_file_xyz.txt")
    assert missing_id == os.path.normcase(os.path.abspath("missing_file_xyz.txt"))

    # Distinct hardlinks must NOT be collapsed into a single candidate
    hl_a = tmp_path / "hardlink_a.txt"
    hl_b = tmp_path / "hardlink_b.txt"
    hl_a.write_text("hardlink needle\n", encoding="utf-8")
    os.link(hl_a, hl_b)
    hl_ordered, _ = _collect_candidate_files(scanner, [str(hl_a), str(hl_b)])
    assert hl_ordered == [str(hl_a), str(hl_b)]

    res_hl_files = runner.invoke(app, ["search", "--cpu", "--files", str(hl_a), str(hl_b)])
    assert res_hl_files.exit_code == 0, res_hl_files.output
    assert [line.strip() for line in res_hl_files.stdout.splitlines() if line.strip()] == [
        str(hl_a),
        str(hl_b),
    ]

    res_hl_search = runner.invoke(
        app, ["search", "--cpu", "--json", "hardlink needle", str(hl_a), str(hl_b)]
    )
    assert res_hl_search.exit_code == 0, res_hl_search.output
    hl_payload = json.loads(res_hl_search.stdout)
    assert hl_payload["total_files"] == 2
    assert hl_payload["total_matches"] == 2

    # CLI JSON search counts equivalent spellings of the same file exactly once
    res = runner.invoke(app, ["search", "--cpu", "--json", "tensor-grep", *alt_spellings])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["total_files"] == 1
    assert payload["total_matches"] == 1


def test_m5_quiet_suppresses_files_files_with_matches_and_citations(tmp_path: Path) -> None:
    target = tmp_path / "doc.txt"
    target.write_text("needle present\n", encoding="utf-8")

    # --files -q
    res_files = runner.invoke(app, ["search", "--cpu", "--files", "-q", str(target)])
    assert res_files.exit_code == 0, res_files.output
    assert res_files.stdout == ""

    # -l -q (match and no-match)
    res_l_hit = runner.invoke(app, ["search", "--cpu", "-l", "-q", "needle", str(target)])
    assert res_l_hit.exit_code == 0, res_l_hit.output
    assert res_l_hit.stdout == ""

    res_l_miss = runner.invoke(app, ["search", "--cpu", "-l", "-q", "NOMATCH_XYZ", str(target)])
    assert res_l_miss.exit_code == 1, res_l_miss.output
    assert res_l_miss.stdout == ""

    # --files-without-match -q
    res_L_hit = runner.invoke(
        app, ["search", "--cpu", "--files-without-match", "-q", "NOMATCH_XYZ", str(target)]
    )
    assert res_L_hit.exit_code == 0, res_L_hit.output
    assert res_L_hit.stdout == ""

    # --citations -q (match and no-match)
    res_cit_hit = runner.invoke(
        app, ["search", "--cpu", "--citations", "-q", "needle", str(target)]
    )
    assert res_cit_hit.exit_code == 0, res_cit_hit.output
    assert res_cit_hit.stdout == ""

    res_cit_miss = runner.invoke(
        app, ["search", "--cpu", "--citations", "-q", "NOMATCH_XYZ", str(target)]
    )
    assert res_cit_miss.exit_code == 1, res_cit_miss.output
    assert res_cit_miss.stdout == ""


def test_candidate_file_identity_resolves_parent_across_directory_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    child = other / "child"
    child.mkdir(parents=True)
    direct = tmp_path / "sample.txt"
    via_other = other / "sample.txt"
    direct.write_text("direct\n", encoding="utf-8")
    via_other.write_text("other\n", encoding="utf-8")

    link = tmp_path / "link"
    try:
        os.symlink(child, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlinks unsupported on host: {exc}")

    monkeypatch.chdir(tmp_path)
    via_link_parent = os.path.join("link", "..", "sample.txt")
    if os.name == "nt":
        # Win32 lexically collapses link\.. before dereferencing link, so both open direct.
        assert Path(via_link_parent).read_text(encoding="utf-8") == "direct\n"
        assert _candidate_file_identity(via_link_parent) == _candidate_file_identity("sample.txt")
    else:
        assert Path(via_link_parent).read_text(encoding="utf-8") == "other\n"
        assert _candidate_file_identity("sample.txt") != _candidate_file_identity(via_link_parent)
        assert _candidate_file_identity(via_link_parent) == _candidate_file_identity(str(via_other))
