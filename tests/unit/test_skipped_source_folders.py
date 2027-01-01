"""An empty answer names the folders that tg skips by name and that hold source."""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli import output_envelope, repo_map, repo_map_coverage_gaps, session_store


def _project(tmp_path: Path, folder: str, name: str = "tool.py") -> Path:
    (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (tmp_path / folder / name).write_text("def hidden():\n    return main()\n", encoding="utf-8")
    return tmp_path


def _skip_gaps(payload: dict) -> list[dict]:
    return [
        g
        for g in payload.get("resolution_gaps", [])
        if "skips these folders by name" in g["reason"]
    ]


@pytest.mark.parametrize(
    "folder", ["build", "dist", "out", "site", "target", "vendor", "src/build"]
)
@pytest.mark.parametrize("max_files", [None, 500])
def test_an_unfound_definition_names_the_skipped_folder(
    tmp_path: Path, folder: str, max_files: int | None
) -> None:
    root = _project(tmp_path, folder)
    payload = repo_map.build_symbol_defs("hidden", root, max_repo_files=max_files)
    assert payload["no_match"] is True
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "coverage_gap"
    (gap,) = _skip_gaps(payload)
    assert gap["files_sample"] == [folder]
    assert folder in gap["remediation"]
    assert folder in payload["incomplete_reason"]
    # The advice works: the rule applies only below the searched folder.
    assert repo_map.build_symbol_defs("hidden", root / folder)["definitions"]


def test_empty_callers_and_references_are_not_called_complete(tmp_path: Path) -> None:
    root = _project(tmp_path, "build")
    for build in (repo_map.build_symbol_callers, repo_map.build_symbol_refs):
        payload = build("main", root)
        assert _skip_gaps(payload), build.__name__
        assert payload["result_incomplete"] is True


def test_third_party_code_does_not_make_empty_callers_incomplete(tmp_path: Path) -> None:
    payload = repo_map.build_symbol_callers("main", _project(tmp_path, "vendor"))
    assert not _skip_gaps(payload)


def test_a_found_definition_stays_complete(tmp_path: Path) -> None:
    payload = repo_map.build_symbol_defs("main", _project(tmp_path, "build"))
    assert payload["definitions"]
    assert not payload.get("result_incomplete")


@pytest.mark.parametrize(
    "case",
    [
        "ignored",
        "contents-ignored",
        "cache-tag",
        "ignores-itself",
        "no-source",
        "artifacts",
        "other-names",
    ],
)
def test_folders_without_project_source_are_not_reported(tmp_path: Path, case: str) -> None:
    folder = "artifacts" if case == "artifacts" else "build"
    root = _project(tmp_path, folder, "data.json" if case == "no-source" else "tool.py")
    if case == "ignored":
        (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    if case == "contents-ignored":
        (root / ".gitignore").write_text("build/*\n", encoding="utf-8")
    if case == "other-names":
        (root / "build" / "tool.py").write_text("x = 1\n", encoding="utf-8")
    if case == "cache-tag":
        (root / "build" / "CACHEDIR.TAG").write_text("Signature: x\n", encoding="utf-8")
    if case == "ignores-itself":
        (root / "build" / ".gitignore").write_text("*\n", encoding="utf-8")
    payload = repo_map.build_symbol_defs("hidden", root)
    assert payload["no_match"] is True
    assert not payload.get("result_incomplete")
    assert not _skip_gaps(payload)


def test_an_ignore_rule_above_the_searched_folder_counts(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    payload = repo_map.build_symbol_defs("hidden", _project(tmp_path / "pkg", "build"))
    assert not _skip_gaps(payload)


def test_a_skipped_folder_inside_a_skipped_folder_is_reported(tmp_path: Path) -> None:
    payload = repo_map.build_symbol_defs("hidden", _project(tmp_path, "build/dist"))
    assert _skip_gaps(payload)


@pytest.mark.parametrize("limit", ["files", "deadline"])
def test_a_look_that_cannot_finish_is_not_called_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    root = _project(tmp_path, "build")
    (root / "build" / "tool.py").write_text("x = 1\n", encoding="utf-8")
    payload = repo_map.build_repo_map(root)
    if limit == "files":
        monkeypatch.setattr(repo_map_coverage_gaps, "_SKIPPED_FOLDER_MAX_FILES", 0)
    gaps = repo_map_coverage_gaps.skipped_folder_gaps(
        payload, "hidden", third_party=True, deadline_monotonic=0.0 if limit == "deadline" else None
    )
    assert [gap["files_sample"] for gap in gaps] == [["build"]]


def test_the_warning_says_how_to_search_the_folder(tmp_path: Path) -> None:
    payload = repo_map.build_symbol_defs("hidden", _project(tmp_path, "build"))
    warning = output_envelope._scan_truncation_warning(payload) or ""
    assert "pass the folder as PATH to search it: build" in warning
    assert "--max-repo-files" not in warning


def test_a_found_answer_does_not_list_the_folders(tmp_path: Path) -> None:
    payload = repo_map.build_symbol_defs("main", _project(tmp_path, "build"))
    assert "skipped_folders" not in payload


def test_an_open_session_notices_a_new_skipped_folder(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    session = session_store.open_session(str(tmp_path))
    payload = session_store._load_session_payload(session.session_id, str(tmp_path))
    assert "skipped_folders" not in payload["repo_map"]
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "tool.py").write_text("def hidden():\n    pass\n", encoding="utf-8")
    payload = session_store._load_session_payload(
        session.session_id, str(tmp_path), refresh_on_stale=True
    )
    assert payload["repo_map"]["skipped_folders"] == [str(tmp_path / "build")]
