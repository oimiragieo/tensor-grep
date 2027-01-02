"""Constants must not crowd out code or read as unused."""

from pathlib import Path

import pytest

from tensor_grep.cli import orient_capsule, prepare_service, repo_map


def test_constants_rank_last_and_add_no_density(tmp_path: Path) -> None:
    path = tmp_path / "mod.py"
    path.write_text(
        "".join(f"C{i} = {i}\n" for i in range(8))
        + "\n\ndef work():\n    return C0\n\n\nclass Thing:\n    pass\n",
        encoding="utf-8",
    )
    repo = repo_map.build_repo_map(tmp_path)
    (central,) = orient_capsule._central_files_from_map(repo, max_central_files=1)
    assert {s["kind"] for s in central["symbols"][:2]} == {"class", "function"}
    assert central["score"] == 2.0


def test_prepare_does_not_count_callers_of_a_constant(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text(
        "MAX_RETRIES = 3\n\n\ndef work():\n    return MAX_RETRIES\n", encoding="utf-8"
    )
    floor, _ = prepare_service._build_prepare_blast_radius_floor(
        path=str(tmp_path),
        rm=repo_map.build_repo_map(tmp_path),
        target={"symbol": "MAX_RETRIES", "kind": "constant"},
        call_site_evidence={"status": "collected_no_call_sites"},
        related_call_sites=[],
        deadline_monotonic=None,
    )
    assert floor["callers_count"] is None
    assert "tg refs" in floor["callers_count_note"]


@pytest.mark.parametrize("cut_short", [False, True])
def test_prepare_constant_note_names_the_folder_and_the_cut(
    tmp_path: Path, cut_short: bool
) -> None:
    (tmp_path / "mod.py").write_text("MAX_RETRIES = 3\n", encoding="utf-8")
    floor, _ = prepare_service._build_prepare_blast_radius_floor(
        path=str(tmp_path),
        rm=repo_map.build_repo_map(tmp_path),
        target={"symbol": "MAX_RETRIES", "kind": "constant"},
        call_site_evidence={"status": "collected_no_call_sites"},
        related_call_sites=[],
        deadline_monotonic=0.0 if cut_short else None,
    )
    note = floor["callers_count_note"]
    assert str(tmp_path) in note
    assert ("not called" in note) is not floor["possibly_incomplete"]
