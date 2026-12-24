"""The render deadline must bound the real map build, not only downstream rendering."""

import time

import pytest

from tensor_grep.cli import repo_map


@pytest.mark.parametrize(
    "mode", ["expired-render", "healthy-render", "default-render", "expired-build"]
)
def test_render_deadline_reaches_real_build_and_walk(tmp_path, monkeypatch, mode):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="render-deadline-fixture"\nversion="0.0.0"\n', encoding="utf-8"
    )
    (tmp_path / "sample.py").write_text(
        "def answer():\n    return 42\n\ndef caller():\n    return answer()\n", encoding="utf-8"
    )
    deadline = (
        None
        if mode == "default-render"
        else time.monotonic() + (60 if mode == "healthy-render" else -1)
    )
    real_build, real_walk = repo_map.build_repo_map, repo_map._iter_repo_files
    builds, walks = [], []

    def build(*args, **kwargs):
        result = real_build(*args, **kwargs)
        builds.append((kwargs.get("deadline_monotonic"), result))
        return result

    def walk(*args, **kwargs):
        result = real_walk(*args, **kwargs)
        walks.append((kwargs.get("deadline_monotonic"), result))
        return result

    monkeypatch.setattr(repo_map, "build_repo_map", build)
    monkeypatch.setattr(repo_map, "_iter_repo_files", walk)
    if mode == "expired-build":
        result = repo_map.build_repo_map(tmp_path, max_repo_files=10, deadline_monotonic=deadline)
    else:
        result = repo_map.build_symbol_blast_radius_render(
            "answer", tmp_path, max_repo_files=10, deadline_monotonic=deadline
        )

    assert len(builds) == 1
    if mode.startswith("expired"):
        assert builds[0][0] == deadline, "deadline dropped before real build"
        assert walks and all(value == deadline for value, _paths in walks)
        assert all(not paths for _value, paths in walks)
        assert builds[0][1]["deadline_limit"]["files_scanned"] == 0
        assert builds[0][1]["symbols"] == []
    else:
        assert builds[0][1]["symbols"]
        assert result["definitions"]
        assert not result.get("partial")
        if mode == "default-render":
            assert builds[0][0] is None
            assert walks and all(value is None for value, _paths in walks)


def _seed_fixture(root):
    for index in range(6):
        (root / f"m{index}.py").write_text(
            f"def target_symbol_{index}():\n    return target_symbol\n", encoding="utf-8"
        )


def test_literal_seed_scan_reads_nothing_after_the_deadline(tmp_path, monkeypatch):
    """`tg agent --deadline N` overshot by ~10s on a 2,000-file repo: the literal-seed rescue
    for a deadline-truncated scan read every file with no deadline of its own."""
    _seed_fixture(tmp_path)
    real_contains = repo_map._file_contains_literal_symbol
    reads = []

    def counting(path, symbol):
        reads.append(path)
        return real_contains(path, symbol)

    monkeypatch.setattr(repo_map, "_file_contains_literal_symbol", counting)

    assert repo_map._literal_symbol_seed_files(tmp_path, "target_symbol", existing_files=[])
    assert reads, "control: without a deadline the scan must read candidates"
    reads.clear()

    expired = repo_map._literal_symbol_seed_files(
        tmp_path, "target_symbol", existing_files=[], deadline_monotonic=time.monotonic() - 1
    )
    assert expired == []
    assert reads == []


def test_blast_radius_passes_its_deadline_to_the_literal_seed_scan(tmp_path, monkeypatch):
    _seed_fixture(tmp_path)
    real_seed = repo_map._literal_symbol_seed_files
    seen = []

    def spy(*args, **kwargs):
        seen.append(kwargs.get("deadline_monotonic"))
        return real_seed(*args, **kwargs)

    monkeypatch.setattr(repo_map, "_literal_symbol_seed_files", spy)

    # max_repo_files=1 truncates the scan, so the absent symbol is a possibly-truncated no_match.
    repo_map.build_symbol_blast_radius(
        "target_symbol", tmp_path, max_repo_files=1, deadline_seconds=600.0
    )

    assert len(seen) == 1 and seen[0] is not None
