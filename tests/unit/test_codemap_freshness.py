"""Bidirectional-oracle freshness tests for `tg codemap --check` (Section 4 of the build spec): a
check that can only ever pass, or only ever fail, is not a check. Every "fresh" assertion here has
a matching "this exact mutation flips it to stale" sibling.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tensor_grep.cli import codemap_artifacts
from tensor_grep.cli.codemap import build_codemap, check_codemap_freshness
from tensor_grep.cli.codemap_publication import Publication

FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "codemap_repo"


def _copy_fixture(dest_parent: Path) -> Path:
    dest = dest_parent / "repo"
    shutil.copytree(FIXTURE_ROOT, dest)
    return dest


# ---------------------------------------------------------------------------
# (9) fresh map exits 0 (manifest, no git) / (10) edit/add/delete each flips to stale
# ---------------------------------------------------------------------------


def test_fresh_map_check_passes_with_manifest_oracle_no_git(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    build_codemap(repo)  # tmp_path is not inside any git repo -> git oracle is "unavailable"

    result = check_codemap_freshness(repo)
    assert result["fresh"] is True, result["reason"]


@pytest.mark.parametrize("mutation", ["edit", "add", "delete"])
def test_any_tree_mutation_flips_check_to_stale(tmp_path: Path, mutation: str) -> None:
    repo = _copy_fixture(tmp_path)
    build_codemap(repo)

    fresh_before = check_codemap_freshness(repo)
    assert fresh_before["fresh"] is True, fresh_before["reason"]

    target = repo / "pkg" / "core.py"
    if mutation == "edit":
        target.write_text(target.read_text(encoding="utf-8") + "\n# mutated\n", encoding="utf-8")
    elif mutation == "add":
        (repo / "pkg" / "new_module.py").write_text(
            "def new_fn():\n    return 1\n", encoding="utf-8"
        )
    else:
        target.unlink()

    result = check_codemap_freshness(repo)
    assert result["fresh"] is False, f"expected stale after {mutation!r}, got fresh"
    assert result["reason"]


def test_repeated_fresh_checks_are_stable(tmp_path: Path) -> None:
    """A check that never mutates state must return the same verdict every time it is called."""
    repo = _copy_fixture(tmp_path)
    build_codemap(repo)

    first = check_codemap_freshness(repo)
    second = check_codemap_freshness(repo)
    assert first == second


# ---------------------------------------------------------------------------
# (11) missing/corrupt coverage exits 1
# ---------------------------------------------------------------------------


def test_missing_coverage_json_is_stale(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    # No build_codemap call -> _coverage.json never existed.
    result = check_codemap_freshness(repo)
    assert result["fresh"] is False
    assert "missing" in result["reason"].lower()


def test_corrupt_coverage_json_is_stale(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    payload = build_codemap(repo)

    coverage_path = Path(payload["out"]) / "_coverage.json"
    coverage_path.write_text("{not valid json", encoding="utf-8")

    result = check_codemap_freshness(repo)
    assert result["fresh"] is False
    assert "json" in result["reason"].lower()


def test_non_object_coverage_json_is_stale(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    payload = build_codemap(repo)

    coverage_path = Path(payload["out"]) / "_coverage.json"
    coverage_path.write_text("[1, 2, 3]", encoding="utf-8")

    result = check_codemap_freshness(repo)
    assert result["fresh"] is False


# ---------------------------------------------------------------------------
# (12) git oracle commit+dirty transitions (tmp git repo)
# ---------------------------------------------------------------------------


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


@pytest.fixture
def git_fixture_repo(tmp_path: Path) -> Path:
    repo = _copy_fixture(tmp_path)
    # The generated map's own output is untracked immediately after `build_codemap` writes it;
    # `_repo_revision_identity`'s git-dirty signal is repo-wide (it has no --out-aware pathspec,
    # and this test suite must not modify that shared, multi-consumer helper to add one -- see
    # the "additive, read-only over shared infra" rule). Gitignoring the output directory keeps
    # THIS test isolated to the git oracle itself instead of confounding it with "did you commit
    # the regenerated pages" (a real, separate product question the final report calls out).
    (repo / ".gitignore").write_text("docs/code-map/\n", encoding="utf-8")
    _run_git(["init", "-b", "main", "."], cwd=repo)
    _run_git(["config", "user.email", "test@example.com"], cwd=repo)
    _run_git(["config", "user.name", "Test User"], cwd=repo)
    _run_git(["add", "-A"], cwd=repo)
    _run_git(["commit", "-m", "initial commit"], cwd=repo)
    return repo


def test_git_oracle_fresh_on_clean_repo(git_fixture_repo: Path) -> None:
    build_codemap(git_fixture_repo)
    result = check_codemap_freshness(git_fixture_repo)
    assert result["fresh"] is True, result["reason"]


def test_git_oracle_detects_new_commit(git_fixture_repo: Path) -> None:
    build_codemap(git_fixture_repo)

    core_py = git_fixture_repo / "pkg" / "core.py"
    core_py.write_text(core_py.read_text(encoding="utf-8") + "\n# more\n", encoding="utf-8")
    _run_git(["add", "-A"], cwd=git_fixture_repo)
    _run_git(["commit", "-m", "second commit"], cwd=git_fixture_repo)

    result = check_codemap_freshness(git_fixture_repo)
    assert result["fresh"] is False
    assert "git" in result["reason"].lower()


def test_git_oracle_detects_dirty_worktree(git_fixture_repo: Path) -> None:
    build_codemap(git_fixture_repo)

    core_py = git_fixture_repo / "pkg" / "core.py"
    core_py.write_text(
        core_py.read_text(encoding="utf-8") + "\n# dirty, uncommitted\n", encoding="utf-8"
    )

    result = check_codemap_freshness(git_fixture_repo)
    assert result["fresh"] is False
    assert "git" in result["reason"].lower()


def test_git_oracle_recovers_fresh_after_committing_the_drift(git_fixture_repo: Path) -> None:
    """Bidirectional: a dirty worktree reads stale, and regenerating + re-checking against that
    SAME (now committed) state reads fresh again -- proves the oracle isn't just permanently
    tripped, it tracks the CURRENT revision identity."""
    core_py = git_fixture_repo / "pkg" / "core.py"
    core_py.write_text(
        core_py.read_text(encoding="utf-8") + "\n# now committed\n", encoding="utf-8"
    )
    _run_git(["add", "-A"], cwd=git_fixture_repo)
    _run_git(["commit", "-m", "second commit"], cwd=git_fixture_repo)

    build_codemap(git_fixture_repo)
    result = check_codemap_freshness(git_fixture_repo)
    assert result["fresh"] is True, result["reason"]


# ---------------------------------------------------------------------------
# (13) truncated scan writes partial+exit-2-equivalent AND --check fails partial
# ---------------------------------------------------------------------------


def test_truncated_scan_writes_partial_and_check_fails(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    payload = build_codemap(repo, max_repo_files=2)  # fixture has far more than 2 files

    assert payload["partial"] is True
    assert payload["partial_reason"] == "scan_limit"
    assert payload["remediation"]

    coverage = json.loads((Path(payload["out"]) / "_coverage.json").read_text(encoding="utf-8"))
    assert coverage["partial"] is True

    result = check_codemap_freshness(repo)
    assert result["fresh"] is False
    assert "partial" in result["reason"].lower()


# ---------------------------------------------------------------------------
# (14) exclude_prefixes end-to-end: regenerating a COMMITTED map must not flip --check to stale
# (the reported false positive) -- proven WITHOUT the .gitignore workaround `git_fixture_repo`
# above needs (its own comment names this exact gap as a "real, separate product question").
# ---------------------------------------------------------------------------


@pytest.fixture
def git_fixture_repo_output_tracked(tmp_path: Path) -> Path:
    """Same setup as `git_fixture_repo` but does NOT gitignore the output dir -- proves the
    exclude_prefixes fix makes the git-dirty oracle output-dir-aware on its own, without needing
    the .gitignore workaround."""
    repo = _copy_fixture(tmp_path)
    _run_git(["init", "-b", "main", "."], cwd=repo)
    _run_git(["config", "user.email", "test@example.com"], cwd=repo)
    _run_git(["config", "user.name", "Test User"], cwd=repo)
    _run_git(["add", "-A"], cwd=repo)
    _run_git(["commit", "-m", "initial commit"], cwd=repo)
    return repo


def test_regenerating_a_committed_map_does_not_flip_check_to_stale(
    git_fixture_repo_output_tracked: Path,
) -> None:
    """The exact false positive this PR fixes: `docs/code-map/` is committed, and a second
    `build_codemap` run rewrites its own pages (a new `generated_at` timestamp at minimum) --
    without output-dir exclusion this reads as a dirty worktree and --check falsely fails."""
    repo = git_fixture_repo_output_tracked
    build_codemap(repo)
    _run_git(["add", "-A"], cwd=repo)
    _run_git(["commit", "-m", "commit first codemap output"], cwd=repo)

    build_codemap(repo)  # regenerate -- rewrites every page's stamp line + generated_at

    result = check_codemap_freshness(repo)
    assert result["fresh"] is True, result["reason"]


def test_first_ever_generation_leaves_an_uncommitted_map_reading_fresh(
    git_fixture_repo_output_tracked: Path,
) -> None:
    """First-ever generation: `docs/code-map/` has never been committed, so git collapses it to a
    single untracked `docs/` entry -- the exclusion must still catch this (ancestor direction)."""
    repo = git_fixture_repo_output_tracked
    build_codemap(repo)  # docs/code-map/ now exists on disk, entirely untracked, never committed

    result = check_codemap_freshness(repo)
    assert result["fresh"] is True, result["reason"]


def test_custom_out_dir_is_also_excluded_from_the_git_dirty_oracle(
    git_fixture_repo_output_tracked: Path,
) -> None:
    """Symmetry: a non-default --out directory must be excluded too, computed dynamically at BOTH
    the stamp site and the --check site -- not hardcoded to `docs/code-map`."""
    repo = git_fixture_repo_output_tracked
    custom_out = repo / "generated-map"

    build_codemap(repo, out=custom_out)
    _run_git(["add", "-A"], cwd=repo)
    _run_git(["commit", "-m", "commit custom-out codemap"], cwd=repo)

    build_codemap(repo, out=custom_out)  # regenerate under the custom out dir

    result = check_codemap_freshness(repo, out=custom_out)
    assert result["fresh"] is True, result["reason"]


def test_unrelated_dirty_file_still_flips_check_to_stale_with_exclusions_active(
    git_fixture_repo_output_tracked: Path,
) -> None:
    """The exclusion must be scoped to the output dir only -- a genuine, unrelated dirty file must
    still flip the check to stale (bidirectional oracle: this can't just always read fresh now)."""
    repo = git_fixture_repo_output_tracked
    build_codemap(repo)
    _run_git(["add", "-A"], cwd=repo)
    _run_git(["commit", "-m", "commit first codemap output"], cwd=repo)

    (repo / "pkg" / "core.py").write_text(
        (repo / "pkg" / "core.py").read_text(encoding="utf-8") + "\n# unrelated edit\n",
        encoding="utf-8",
    )

    result = check_codemap_freshness(repo)
    assert result["fresh"] is False
    assert result["reason"]


# ---------------------------------------------------------------------------
# PATH contract on the check path too.
# ---------------------------------------------------------------------------


def test_check_on_file_path_raises_not_a_directory(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    with pytest.raises(NotADirectoryError):
        check_codemap_freshness(repo / "README.md")


def test_check_on_missing_path_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        check_codemap_freshness(tmp_path / "does-not-exist")


# ---------------------------------------------------------------------------
# (15) Artifact-manifest integrity, bounded stamp decode, and publication lock stability
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_git", [False, True])
def test_missing_index_or_page_artifact_flips_check_to_stale(tmp_path: Path, use_git: bool) -> None:
    repo = _copy_fixture(tmp_path)
    if use_git:
        (repo / ".gitignore").write_text("docs/code-map/\n", encoding="utf-8")
        _run_git(["init", "-b", "main", "."], cwd=repo)
        _run_git(["config", "user.email", "test@example.com"], cwd=repo)
        _run_git(["config", "user.name", "Test User"], cwd=repo)
        _run_git(["add", "-A"], cwd=repo)
        _run_git(["commit", "-m", "initial commit"], cwd=repo)

    payload = build_codemap(repo, index="CODE_MAP.md")
    assert check_codemap_freshness(repo, index="CODE_MAP.md")["fresh"] is True

    index_path = Path(payload["index"])
    assert index_path.name == "CODE_MAP.md"
    index_path.unlink()
    missing_index = check_codemap_freshness(repo, index="CODE_MAP.md")
    assert missing_index["fresh"] is False
    assert "missing" in missing_index["reason"].lower()
    assert "artifact" in missing_index["reason"].lower()

    payload = build_codemap(repo, index="CODE_MAP.md")
    assert check_codemap_freshness(repo, index="CODE_MAP.md")["fresh"] is True
    page_path = next(
        Path(p)
        for p in payload["written_files"]
        if p.endswith(".md") and Path(p) != Path(payload["index"])
    )
    page_path.unlink()
    missing_page = check_codemap_freshness(repo, index="CODE_MAP.md")
    assert missing_page["fresh"] is False
    assert "missing" in missing_page["reason"].lower()
    assert "artifact" in missing_page["reason"].lower()


def test_modified_generated_page_flips_check_to_stale(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    payload = build_codemap(repo, index="CODE_MAP.md")
    assert check_codemap_freshness(repo, index="CODE_MAP.md")["fresh"] is True

    page_path = next(
        Path(p)
        for p in payload["written_files"]
        if p.endswith(".md") and Path(p) != Path(payload["index"])
    )
    page_path.write_text(
        page_path.read_text(encoding="utf-8") + "\n<!-- tampered page -->\n",
        encoding="utf-8",
    )
    tampered_page = check_codemap_freshness(repo, index="CODE_MAP.md")
    assert tampered_page["fresh"] is False
    assert "modified" in tampered_page["reason"].lower()

    payload = build_codemap(repo, index="CODE_MAP.md")
    assert check_codemap_freshness(repo, index="CODE_MAP.md")["fresh"] is True
    index_path = Path(payload["index"])
    index_path.write_text(
        index_path.read_text(encoding="utf-8") + "\n<!-- tampered index -->\n",
        encoding="utf-8",
    )
    tampered_index = check_codemap_freshness(repo, index="CODE_MAP.md")
    assert tampered_index["fresh"] is False
    assert "modified" in tampered_index["reason"].lower()


def test_invalid_utf8_coverage_stamp_returns_stale_instead_of_crashing(tmp_path: Path) -> None:
    repo = _copy_fixture(tmp_path)
    payload = build_codemap(repo)

    coverage_path = Path(payload["out"]) / "_coverage.json"
    coverage_path.write_bytes(b"\xff\xfe")

    result = check_codemap_freshness(repo)
    assert result["fresh"] is False
    assert "utf-8" in result["reason"].lower()


def test_oversized_coverage_stamp_returns_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _copy_fixture(tmp_path)
    build_codemap(repo)

    monkeypatch.setattr(codemap_artifacts, "MAX_STAMP_BYTES", 64)
    result = check_codemap_freshness(repo)
    assert result["fresh"] is False
    assert "size limit" in result["reason"].lower()


@pytest.mark.parametrize("use_git", [False, True])
def test_publication_unchanged_false_returns_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_git: bool
) -> None:
    repo = _copy_fixture(tmp_path)
    if use_git:
        (repo / ".gitignore").write_text("docs/code-map/\n", encoding="utf-8")
        _run_git(["init", "-b", "main", "."], cwd=repo)
        _run_git(["config", "user.email", "test@example.com"], cwd=repo)
        _run_git(["config", "user.name", "Test User"], cwd=repo)
        _run_git(["add", "-A"], cwd=repo)
        _run_git(["commit", "-m", "initial commit"], cwd=repo)

    build_codemap(repo)

    calls = 0

    def fake_unchanged(self: Publication) -> bool:
        nonlocal calls
        calls += 1
        return calls == 1

    monkeypatch.setattr(Publication, "unchanged", fake_unchanged)
    result = check_codemap_freshness(repo)
    assert calls == 2
    assert result["fresh"] is False
    assert "changed" in result["reason"].lower()


# ---------------------------------------------------------------------------
# (16) Non-git --ignore persistence and replay in freshness check (C4-B5.7)
# ---------------------------------------------------------------------------


def _make_ignore_fixture(tmp_path: Path) -> Path:
    repo = tmp_path / "non_git_ignore_repo"
    repo.mkdir()
    (repo / "core.py").write_text("def core_fn():\n    return 1\n", encoding="utf-8")
    (repo / "other.py").write_text("def other_fn():\n    return 2\n", encoding="utf-8")
    (repo / "test_ignored.py").write_text(
        "def test_something():\n    assert True\n", encoding="utf-8"
    )
    return repo


def test_non_git_codemap_with_ignore_filters_passes_freshness_check(tmp_path: Path) -> None:
    repo = _make_ignore_fixture(tmp_path)
    payload = build_codemap(repo, ignore=("core.py", "test_ignored.py"))

    assert payload["files_total"] == 1
    result = check_codemap_freshness(repo)
    assert result["fresh"] is True, result["reason"]


def test_non_git_codemap_with_ignore_filters_detects_non_ignored_edit_and_ignores_ignored_edit(
    tmp_path: Path,
) -> None:
    repo = _make_ignore_fixture(tmp_path)
    build_codemap(repo, ignore=("core.py", "test_ignored.py"))

    assert check_codemap_freshness(repo)["fresh"] is True

    (repo / "core.py").write_text("def core_fn():\n    return 99\n", encoding="utf-8")
    (repo / "test_ignored.py").write_text(
        "def test_something():\n    assert 1 == 1\n", encoding="utf-8"
    )
    ignored_edit = check_codemap_freshness(repo)
    assert ignored_edit["fresh"] is True, ignored_edit["reason"]

    (repo / "other.py").write_text("def other_fn():\n    return 42\n", encoding="utf-8")
    non_ignored_edit = check_codemap_freshness(repo)
    assert non_ignored_edit["fresh"] is False
    assert non_ignored_edit["reason"]


def test_non_git_codemap_legacy_stamp_missing_ignore_key_fails_closed(tmp_path: Path) -> None:
    repo = _make_ignore_fixture(tmp_path)
    payload = build_codemap(repo, ignore=("core.py",))
    coverage_path = Path(payload["out"]) / "_coverage.json"

    coverage_missing = json.loads(coverage_path.read_text(encoding="utf-8"))
    coverage_missing.pop("ignore", None)
    coverage_path.write_text(json.dumps(coverage_missing, indent=2) + "\n", encoding="utf-8")

    missing_res = check_codemap_freshness(repo)
    assert missing_res["fresh"] is False
    assert "unverifiable" in missing_res["reason"].lower()

    coverage_bad = json.loads(coverage_path.read_text(encoding="utf-8"))
    coverage_bad["ignore"] = "bad"
    coverage_path.write_text(json.dumps(coverage_bad, indent=2) + "\n", encoding="utf-8")

    bad_res = check_codemap_freshness(repo)
    assert bad_res["fresh"] is False
    assert "unverifiable" in bad_res["reason"].lower()


def test_normalize_ignore_filters_and_whitespace_round_trip(tmp_path: Path) -> None:
    assert codemap_artifacts.normalize_ignore_filters(None) == []
    assert codemap_artifacts.normalize_ignore_filters([
        "  core.py  ",
        "",
        "   ",
        "core.py",
        "a/*.py",
    ]) == [
        "core.py",
        "a/*.py",
    ]

    repo = _make_ignore_fixture(tmp_path)
    payload = build_codemap(repo, ignore=("  core.py  ", "", "core.py"))
    coverage = json.loads((Path(payload["out"]) / "_coverage.json").read_text(encoding="utf-8"))
    assert coverage["ignore"] == ["core.py"]
    assert check_codemap_freshness(repo)["fresh"] is True


def test_git_codemap_missing_or_unnormalized_ignore_fails_closed(git_fixture_repo: Path) -> None:
    payload = build_codemap(git_fixture_repo)
    assert check_codemap_freshness(git_fixture_repo)["fresh"] is True

    coverage_path = Path(payload["out"]) / "_coverage.json"
    baseline_coverage = json.loads(coverage_path.read_text(encoding="utf-8"))

    # (a) Missing "ignore" key
    missing_coverage = dict(baseline_coverage)
    missing_coverage.pop("ignore", None)
    coverage_path.write_text(json.dumps(missing_coverage, indent=2) + "\n", encoding="utf-8")
    missing_result = check_codemap_freshness(git_fixture_repo)
    assert missing_result["fresh"] is False
    assert "unverifiable" in missing_result["reason"].lower()

    # (b) Non-list/invalid "ignore" and (c) unnormalized "ignore" lists
    for bad_ignore in ("bad", [" core.py "], ["core.py", "core.py"], [""]):
        bad_coverage = dict(baseline_coverage)
        bad_coverage["ignore"] = bad_ignore
        coverage_path.write_text(json.dumps(bad_coverage, indent=2) + "\n", encoding="utf-8")
        bad_result = check_codemap_freshness(git_fixture_repo)
        assert bad_result["fresh"] is False, f"expected stale for ignore={bad_ignore!r}"
        assert "unverifiable" in bad_result["reason"].lower()
