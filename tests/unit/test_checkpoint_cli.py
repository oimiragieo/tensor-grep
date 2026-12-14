import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app
from tests.helpers.checkpoint_creation import requires_checkpoint_creation


def test_checkpoint_create_list_and_undo_restores_non_git_tree(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source_file = project / "sample.py"
    source_file.write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()

    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    payload = json.loads(create_result.stdout)
    assert payload["mode"] == "filesystem-snapshot"
    assert payload["undo_argv"] == [
        "tg",
        "checkpoint",
        "undo",
        payload["checkpoint_id"],
        str(project.resolve()),
    ]
    checkpoint_id = payload["checkpoint_id"]

    list_result = runner.invoke(app, ["checkpoint", "list", str(project), "--json"])
    assert list_result.exit_code == 0
    listed = json.loads(list_result.stdout)
    assert listed["root"] == str(project.resolve())
    assert listed["checkpoint_count"] == 1
    assert listed["checkpoints"][0]["checkpoint_id"] == checkpoint_id

    source_file.write_text("print('after')\n", encoding="utf-8")
    extra_file = project / "generated.py"
    extra_file.write_text("print('new')\n", encoding="utf-8")

    undo_result = runner.invoke(
        app,
        ["checkpoint", "undo", checkpoint_id, str(project), "--json"],
    )
    assert undo_result.exit_code == 0
    restored = json.loads(undo_result.stdout)
    assert restored["checkpoint_id"] == checkpoint_id
    assert restored["mode"] == "filesystem-snapshot"
    assert source_file.read_text(encoding="utf-8") == "print('before')\n"
    assert not extra_file.exists()


def test_checkpoint_create_for_file_scope_only_restores_that_file(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source_file = project / "sample.py"
    source_file.write_text("print('before')\n", encoding="utf-8")
    sibling_file = project / "notes.txt"
    sibling_file.write_text("leave me alone\n", encoding="utf-8")

    runner = CliRunner()

    create_result = runner.invoke(app, ["checkpoint", "create", str(source_file), "--json"])
    assert create_result.exit_code == 0
    payload = json.loads(create_result.stdout)
    assert payload["mode"] == "filesystem-snapshot"
    assert payload["root"] == str(project.resolve())
    assert payload["file_count"] == 1
    assert payload["undo_argv"] == [
        "tg",
        "checkpoint",
        "undo",
        payload["checkpoint_id"],
        str(source_file.resolve()),
    ]
    checkpoint_id = payload["checkpoint_id"]

    source_file.write_text("print('after')\n", encoding="utf-8")
    sibling_file.write_text("still present\n", encoding="utf-8")
    generated_file = project / "generated.py"
    generated_file.write_text("print('new')\n", encoding="utf-8")

    undo_result = runner.invoke(
        app,
        ["checkpoint", "undo", checkpoint_id, str(source_file), "--json"],
    )

    assert undo_result.exit_code == 0
    assert source_file.read_text(encoding="utf-8") == "print('before')\n"
    assert sibling_file.read_text(encoding="utf-8") == "still present\n"
    assert generated_file.exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
def test_checkpoint_create_for_file_inside_git_repo_stays_file_scoped(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    source_dir = project / "src"
    source_dir.mkdir()
    source_file = source_dir / "sample.py"
    source_file.write_text("print('before')\n", encoding="utf-8")
    sibling_file = source_dir / "notes.txt"
    sibling_file.write_text("leave me alone\n", encoding="utf-8")
    ignored_dir = project / "artifacts" / "external_repos" / "chalk"
    ignored_dir.mkdir(parents=True)
    ignored_file = ignored_dir / "README.md"
    ignored_file.write_text("ignored\n", encoding="utf-8")
    (project / ".gitignore").write_text("artifacts/\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=project, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "tg@example.com"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "tensor-grep"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(["git", "add", "."], cwd=project, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(source_file), "--json"])

    assert create_result.exit_code == 0
    payload = json.loads(create_result.stdout)
    assert payload["mode"] == "filesystem-snapshot"
    assert payload["root"] == str(source_dir.resolve())
    assert payload["file_count"] == 1
    checkpoint_id = payload["checkpoint_id"]

    source_file.write_text("print('after')\n", encoding="utf-8")
    sibling_file.write_text("still present\n", encoding="utf-8")

    undo_result = runner.invoke(
        app,
        ["checkpoint", "undo", checkpoint_id, str(source_file), "--json"],
    )

    assert undo_result.exit_code == 0
    assert source_file.read_text(encoding="utf-8") == "print('before')\n"
    assert sibling_file.read_text(encoding="utf-8") == "still present\n"
    assert ignored_file.read_text(encoding="utf-8") == "ignored\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
@requires_checkpoint_creation
def test_checkpoint_undo_git_scope_uses_git_entries_instead_of_filesystem_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    source_file = project / "sample.py"
    source_file.write_text("print('before')\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=project, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "tg@example.com"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "tensor-grep"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(["git", "add", "."], cwd=project, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )

    from tensor_grep.cli import checkpoint_store

    checkpoint = checkpoint_store.create_checkpoint(str(project))
    source_file.write_text("print('after')\n", encoding="utf-8")

    def fail_filesystem_walk(root: Path) -> dict[str, bool]:
        raise AssertionError(f"filesystem walk should not run for git checkpoint undo: {root}")

    monkeypatch.setattr(checkpoint_store, "_filesystem_snapshot_entries", fail_filesystem_walk)

    restored = checkpoint_store.undo_checkpoint(checkpoint.checkpoint_id, str(project))

    assert restored.mode == "git-worktree-snapshot"
    assert source_file.read_text(encoding="utf-8") == "print('before')\n"


def test_checkpoint_list_explains_empty_scope(tmp_path: Path, monkeypatch) -> None:
    from tensor_grep.cli import checkpoint_store

    monkeypatch.setattr(checkpoint_store, "discover_nearby_checkpoint_scopes", lambda _path=".": [])

    runner = CliRunner()
    result = runner.invoke(app, ["checkpoint", "list", str(tmp_path)])

    assert result.exit_code == 0
    assert f"Checkpoint root: {tmp_path.resolve()}" in result.stdout
    assert "No checkpoints found under this scope." in result.stdout
    assert "Use `tg checkpoint list PATH --discover`" in result.stdout


def test_checkpoint_list_discover_finds_child_checkpoint_scope(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    discover_result = runner.invoke(
        app,
        ["checkpoint", "list", str(workspace), "--discover", "--json"],
    )

    assert discover_result.exit_code == 0
    payload = json.loads(discover_result.stdout)
    assert payload["checkpoint_count"] == 1
    assert payload["discovered_scopes"][0]["root"] == str(project.resolve())
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


def test_checkpoint_list_discover_finds_artifacts_checkpoint_scope(tmp_path: Path) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "artifacts" / "rewrite_checkpoint_case_codex"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]
    checkpoint_store._discovery_cache_path(workspace.resolve()).unlink(missing_ok=True)

    discover_result = runner.invoke(
        app,
        ["checkpoint", "list", str(workspace), "--discover", "--json"],
    )

    assert discover_result.exit_code == 0
    payload = json.loads(discover_result.stdout)
    assert payload["checkpoint_count"] == 1
    assert payload["discovered_scopes"][0]["root"] == str(project.resolve())
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


def test_checkpoint_snapshot_still_excludes_artifacts_content(tmp_path: Path) -> None:
    project = tmp_path / "project"
    artifacts = project / "artifacts"
    artifacts.mkdir(parents=True)
    (project / "sample.py").write_text("print('tracked')\n", encoding="utf-8")
    (artifacts / "generated.py").write_text("print('generated')\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["checkpoint", "create", str(project), "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["mode"] == "filesystem-snapshot"
    assert payload["file_count"] == 1


@requires_checkpoint_creation
def test_checkpoint_discover_ignores_stale_false_negative_cache_for_artifacts_policy(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "artifacts" / "rewrite_checkpoint_case_codex"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")
    checkpoint = checkpoint_store.create_checkpoint(str(project))
    cache_path = checkpoint_store._discovery_cache_path(workspace.resolve())
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps({
            "version": max(0, checkpoint_store._DISCOVERY_CACHE_VERSION - 1),
            "entries": {
                checkpoint_store._discovery_cache_key(
                    full=False,
                    max_depth=checkpoint_store._DISCOVERY_MAX_DEPTH,
                ): {
                    "created_at_epoch_s": time.time(),
                    "index_paths": [],
                }
            },
        }),
        encoding="utf-8",
    )

    scopes = checkpoint_store.discover_checkpoint_scopes(str(workspace))

    assert scopes
    assert scopes[0].root == str(project.resolve())
    assert scopes[0].checkpoints[0].checkpoint_id == checkpoint.checkpoint_id


def test_checkpoint_discovery_cache_preserves_truncated_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    (workspace / "one").mkdir(parents=True)
    (workspace / "two").mkdir()
    monkeypatch.setattr(checkpoint_store, "_DISCOVERY_MAX_DIRECTORIES", 1)

    first = checkpoint_store.discover_checkpoint_scopes_result(str(workspace))
    assert first.truncated is True

    def fail_bounded_walk(*_args, **_kwargs):
        raise AssertionError("cached truncated discovery should avoid tree walk")

    monkeypatch.setattr(checkpoint_store, "_bounded_checkpoint_index_paths", fail_bounded_walk)

    second = checkpoint_store.discover_checkpoint_scopes_result(str(workspace))

    assert second.truncated is True


def test_checkpoint_list_discover_help_mentions_artifacts_exception() -> None:
    result = CliRunner().invoke(app, ["checkpoint", "list", "--help"])

    assert result.exit_code == 0
    assert "artifacts" in result.stdout
    assert "checkpoint scopes" in result.stdout


def test_checkpoint_list_auto_discovers_child_scope_when_direct_scope_is_empty(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["checkpoint_count"] == 1
    assert payload["auto_discovered"] is True
    assert payload["discovered_scopes"][0]["root"] == str(project.resolve())
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


def test_checkpoint_list_auto_discovery_checks_nearby_only(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    nested_project = workspace / "group" / "deep_project"
    project.mkdir(parents=True)
    nested_project.mkdir(parents=True)
    (project / "sample.py").write_text("print('nearby')\n", encoding="utf-8")
    (nested_project / "sample.py").write_text("print('nested')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]
    nested_result = runner.invoke(app, ["checkpoint", "create", str(nested_project), "--json"])
    assert nested_result.exit_code == 0

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["checkpoint_count"] == 1
    assert payload["auto_discovered"] is True
    assert [scope["root"] for scope in payload["discovered_scopes"]] == [str(project.resolve())]
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


def test_checkpoint_list_discover_keeps_bounded_recursive_opt_in(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    nested_project = workspace / "group" / "deep_project"
    nested_project.mkdir(parents=True)
    (nested_project / "sample.py").write_text("print('nested')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(nested_project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--discover", "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["checkpoint_count"] == 1
    assert payload["discovered_scopes"][0]["root"] == str(nested_project.resolve())
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


@requires_checkpoint_creation
def test_checkpoint_discover_reuses_valid_index_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")
    checkpoint = checkpoint_store.create_checkpoint(str(project))

    first = checkpoint_store.discover_checkpoint_scopes(str(workspace))
    assert first[0].checkpoints[0].checkpoint_id == checkpoint.checkpoint_id

    def fail_bounded_walk(*_args, **_kwargs):
        raise AssertionError("valid checkpoint discovery cache should avoid tree walk")

    monkeypatch.setattr(checkpoint_store, "_bounded_checkpoint_index_paths", fail_bounded_walk)

    second = checkpoint_store.discover_checkpoint_scopes(str(workspace))

    assert second[0].root == str(project.resolve())
    assert second[0].checkpoints[0].checkpoint_id == checkpoint.checkpoint_id


@requires_checkpoint_creation
def test_checkpoint_create_primes_parent_discovery_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "group" / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    checkpoint = checkpoint_store.create_checkpoint(str(project))
    cache_path = checkpoint_store._discovery_cache_path(workspace.resolve())
    assert cache_path.exists()

    def fail_bounded_walk(*_args, **_kwargs):
        raise AssertionError("primed checkpoint discovery should avoid tree walk")

    monkeypatch.setattr(checkpoint_store, "_bounded_checkpoint_index_paths", fail_bounded_walk)

    scopes = checkpoint_store.discover_checkpoint_scopes(str(workspace))

    assert [scope.root for scope in scopes] == [str(project.resolve())]
    assert scopes[0].checkpoints[0].checkpoint_id == checkpoint.checkpoint_id


def test_checkpoint_discovery_cache_roots_never_include_filesystem_anchor(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli import checkpoint_store

    anchor = Path(tmp_path.anchor)
    shallow_root = anchor / "tg-cache-root-a" / "tg-cache-root-b" / "tg-cache-root-c"

    cache_roots = checkpoint_store._bounded_discovery_cache_roots_for_checkpoint(shallow_root)

    assert anchor not in cache_roots
    assert all(candidate.parent != candidate for candidate in cache_roots)


def test_checkpoint_discovery_cache_roots_stop_at_user_home(tmp_path: Path, monkeypatch) -> None:
    from tensor_grep.cli import checkpoint_store

    home = tmp_path / "Users" / "oimir"
    project = home / "fixture" / "project"
    project.mkdir(parents=True)
    monkeypatch.setattr(
        checkpoint_store,
        "_checkpoint_discovery_home_boundary",
        lambda: home.resolve(),
    )

    cache_roots = checkpoint_store._bounded_discovery_cache_roots_for_checkpoint(project)

    assert home.resolve() in cache_roots
    assert home.resolve().parent not in cache_roots


@requires_checkpoint_creation
def test_checkpoint_create_does_not_fail_when_parent_cache_is_unwritable(
    tmp_path: Path, monkeypatch
) -> None:
    from tensor_grep.cli import checkpoint_store

    project = tmp_path / "Users" / "oimir" / "fixture" / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")
    blocked_root = project.resolve().parent
    blocked_file = tmp_path / "blocked-cache-parent"
    blocked_file.write_text("not a directory\n", encoding="utf-8")
    original_discovery_cache_path = checkpoint_store._discovery_cache_path

    def guarded_discovery_cache_path(search_root: Path) -> Path:
        if search_root == blocked_root:
            return blocked_file / "child" / "checkpoint-discovery-cache.json"
        return original_discovery_cache_path(search_root)

    monkeypatch.setattr(
        checkpoint_store,
        "_discovery_cache_path",
        guarded_discovery_cache_path,
    )

    checkpoint = checkpoint_store.create_checkpoint(str(project))

    assert checkpoint.checkpoint_id.startswith("ckpt-")


@requires_checkpoint_creation
def test_checkpoint_create_merges_parent_discovery_cache(tmp_path: Path) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")
    checkpoint_store.create_checkpoint(str(project))

    assert checkpoint_store.discover_checkpoint_scopes(str(workspace))
    cache_path = checkpoint_store._discovery_cache_path(workspace.resolve())
    assert cache_path.exists()

    second_project = workspace / "second"
    second_project.mkdir()
    (second_project / "sample.py").write_text("print('second')\n", encoding="utf-8")
    second_checkpoint = checkpoint_store.create_checkpoint(str(second_project))

    scopes = checkpoint_store.discover_checkpoint_scopes(str(workspace))
    assert cache_path.exists()
    assert [scope.root for scope in scopes] == [
        str(project.resolve()),
        str(second_project.resolve()),
    ]
    assert scopes[1].checkpoints[0].checkpoint_id == second_checkpoint.checkpoint_id


def test_checkpoint_list_discover_uses_primed_cache_for_multiple_scopes_without_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    checkpoint_ids: list[str] = []
    runner = CliRunner()
    for index in range(4):
        project = workspace / f"project-{index}"
        project.mkdir(parents=True)
        (project / "sample.py").write_text(f"print({index})\n", encoding="utf-8")
        create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
        assert create_result.exit_code == 0
        checkpoint_ids.append(json.loads(create_result.stdout)["checkpoint_id"])

    def fail_bounded_walk(*_args, **_kwargs):
        raise AssertionError("primed checkpoint discovery should avoid tree walk")

    monkeypatch.setattr(checkpoint_store, "_bounded_checkpoint_index_paths", fail_bounded_walk)

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--discover", "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["checkpoint_count"] == 4
    assert [scope["checkpoints"][0]["checkpoint_id"] for scope in payload["discovered_scopes"]] == (
        checkpoint_ids
    )


@requires_checkpoint_creation
def test_checkpoint_discover_rebuilds_missing_index_from_metadata(tmp_path: Path) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")
    checkpoint = checkpoint_store.create_checkpoint(str(project))
    checkpoint_store._index_path(project.resolve()).unlink()

    scopes = checkpoint_store.discover_checkpoint_scopes(str(workspace))

    assert [scope.root for scope in scopes] == [str(project.resolve())]
    assert scopes[0].checkpoints[0].checkpoint_id == checkpoint.checkpoint_id
    assert checkpoint_store._index_path(project.resolve()).exists()


def test_checkpoint_list_discover_reports_truncated_bounded_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")
    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_store._discovery_cache_path(workspace.resolve()).unlink()
    monkeypatch.setattr(checkpoint_store, "_DISCOVERY_MAX_DIRECTORIES", 1)

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--discover", "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["truncated"] is True
    assert "use --discover-full" in payload["warning"]


def test_checkpoint_list_auto_discovery_does_not_use_unbounded_rglob(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    def fail_rglob(self: Path, pattern: str):
        raise AssertionError(f"unbounded rglob should not run for {self} pattern={pattern}")

    monkeypatch.setattr(Path, "rglob", fail_rglob)

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["auto_discovered"] is True
    assert payload["discovered_scopes"][0]["root"] == str(project.resolve())
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


def test_checkpoint_list_auto_discovery_does_not_use_bounded_recursive_walk(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    def fail_bounded_walk(*_args, **_kwargs):
        raise AssertionError("default checkpoint list should not use bounded recursive discovery")

    monkeypatch.setattr(checkpoint_store, "_bounded_checkpoint_index_paths", fail_bounded_walk)

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["auto_discovered"] is True
    assert payload["discovered_scopes"][0]["root"] == str(project.resolve())
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


def test_checkpoint_list_default_discovery_skips_generated_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    generated_project = workspace / "node_modules" / "dep"
    generated_project.mkdir(parents=True)
    (generated_project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(generated_project), "--json"])
    assert create_result.exit_code == 0

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["checkpoint_count"] == 0
    assert "auto_discovered" not in payload
    assert "discovered_scopes" not in payload


def test_checkpoint_list_discover_full_can_include_generated_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    generated_project = workspace / "node_modules" / "dep"
    generated_project.mkdir(parents=True)
    (generated_project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(generated_project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    list_result = runner.invoke(
        app,
        ["checkpoint", "list", str(workspace), "--discover-full", "--json"],
    )

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["checkpoint_count"] == 1
    assert payload["discovered_scopes"][0]["root"] == str(generated_project.resolve())
    assert payload["discovered_scopes"][0]["checkpoints"][0]["checkpoint_id"] == checkpoint_id


def test_checkpoint_list_keeps_direct_scope_when_records_exist(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (workspace / "workspace.py").write_text("print('workspace')\n", encoding="utf-8")
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    workspace_create = runner.invoke(app, ["checkpoint", "create", str(workspace), "--json"])
    assert workspace_create.exit_code == 0
    workspace_checkpoint_id = json.loads(workspace_create.stdout)["checkpoint_id"]
    child_create = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert child_create.exit_code == 0

    list_result = runner.invoke(app, ["checkpoint", "list", str(workspace), "--json"])

    assert list_result.exit_code == 0
    payload = json.loads(list_result.stdout)
    assert payload["root"] == str(workspace.resolve())
    assert payload["checkpoint_count"] == 1
    assert payload["checkpoints"][0]["checkpoint_id"] == workspace_checkpoint_id
    assert "discovered_scopes" not in payload


def test_checkpoint_undo_last_restores_latest_child_scope_checkpoint(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    source_file = project / "sample.py"
    source_file.write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    first_create = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert first_create.exit_code == 0
    source_file.write_text("print('middle')\n", encoding="utf-8")
    second_create = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert second_create.exit_code == 0
    latest_checkpoint_id = json.loads(second_create.stdout)["checkpoint_id"]
    source_file.write_text("print('after')\n", encoding="utf-8")

    undo_result = runner.invoke(app, ["checkpoint", "undo", "--last", str(workspace), "--json"])

    assert undo_result.exit_code == 0
    restored = json.loads(undo_result.stdout)
    assert restored["checkpoint_id"] == latest_checkpoint_id
    assert restored["root"] == str(project.resolve())
    assert source_file.read_text(encoding="utf-8") == "print('middle')\n"


def test_checkpoint_undo_last_uses_cached_nested_scope_without_tree_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import checkpoint_store

    workspace = tmp_path / "workspace"
    project = workspace / "group" / "project"
    project.mkdir(parents=True)
    source_file = project / "sample.py"
    source_file.write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]
    source_file.write_text("print('after')\n", encoding="utf-8")

    def fail_bounded_walk(*_args, **_kwargs):
        raise AssertionError("undo --last should use cached discovery instead of tree walk")

    monkeypatch.setattr(checkpoint_store, "_bounded_checkpoint_index_paths", fail_bounded_walk)

    undo_result = runner.invoke(app, ["checkpoint", "undo", "--last", str(workspace), "--json"])

    assert undo_result.exit_code == 0
    restored = json.loads(undo_result.stdout)
    assert restored["checkpoint_id"] == checkpoint_id
    assert restored["root"] == str(project.resolve())
    assert source_file.read_text(encoding="utf-8") == "print('before')\n"


def test_checkpoint_undo_last_rejects_broad_path_with_multiple_child_scopes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project_a = workspace / "project-a"
    project_b = workspace / "project-b"
    project_a.mkdir(parents=True)
    project_b.mkdir()
    (project_a / "sample.py").write_text("print('a')\n", encoding="utf-8")
    (project_b / "sample.py").write_text("print('b')\n", encoding="utf-8")

    runner = CliRunner()
    assert runner.invoke(app, ["checkpoint", "create", str(project_a), "--json"]).exit_code == 0
    assert runner.invoke(app, ["checkpoint", "create", str(project_b), "--json"]).exit_code == 0

    undo_result = runner.invoke(app, ["checkpoint", "undo", "--last", str(workspace)])

    assert undo_result.exit_code == 1
    assert "Multiple checkpoint scopes found" in undo_result.stderr
    assert "pass a narrower PATH or explicit checkpoint id" in undo_result.stderr


def test_checkpoint_undo_last_rejects_explicit_checkpoint_id(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "sample.py").write_text("print('before')\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    undo_result = runner.invoke(app, ["checkpoint", "undo", checkpoint_id, str(project), "--last"])

    assert undo_result.exit_code == 1
    assert "Use either a checkpoint id or --last, not both." in undo_result.stderr


def test_checkpoint_undo_last_fails_clearly_when_no_checkpoints(tmp_path: Path) -> None:
    runner = CliRunner()

    undo_result = runner.invoke(app, ["checkpoint", "undo", "--last", str(tmp_path)])

    assert undo_result.exit_code == 1
    assert "No checkpoints found" in undo_result.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
def test_checkpoint_create_and_undo_reports_git_mode(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    source_file = project / "sample.py"
    source_file.write_text("print('before')\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=project, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "tg@example.com"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "tensor-grep"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(["git", "add", "."], cwd=project, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(project), "--json"])
    assert create_result.exit_code == 0
    payload = json.loads(create_result.stdout)
    assert payload["mode"] == "git-worktree-snapshot"
    checkpoint_id = payload["checkpoint_id"]

    source_file.write_text("print('changed')\n", encoding="utf-8")
    untracked = project / "notes.txt"
    untracked.write_text("scratch\n", encoding="utf-8")

    undo_result = runner.invoke(
        app,
        ["checkpoint", "undo", checkpoint_id, str(project), "--json"],
    )
    assert undo_result.exit_code == 0
    restored = json.loads(undo_result.stdout)
    assert restored["mode"] == "git-worktree-snapshot"
    assert source_file.read_text(encoding="utf-8") == "print('before')\n"
    assert not untracked.exists()


# --- audit #130d: checkpoint create on a repo containing a git submodule / embedded repo ---
#
# `git ls-files` reports a submodule (or any nested repo tracked as a gitlink, mode 160000)
# as ONE path -- it never expands into the submodule's own tracked files -- and that path is
# a real directory on disk (e.g. `benchmarks/external_repos/chalk` in this very repo). Before
# the fix, `_git_snapshot_entries` had no `is_dir()` guard, so the gitlink path was recorded
# as an existing entry and `create_checkpoint`'s copy loop tried `shutil.copy2()` on a
# directory, crashing (`IsADirectoryError` on POSIX, `PermissionError` on Windows -- the OS
# error class differs by platform, but both are avoided entirely by skipping the entry).


def _init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "tg@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "tensor-grep"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )


def _git_commit_all(path: Path, message: str) -> None:
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )


def _add_nested_repo_as_gitlink(project: Path, rel_path: str) -> Path:
    """Create a standalone nested git repo at ``project/rel_path`` and register it in
    ``project``'s index as a gitlink (mode 160000) -- the same on-disk shape as a real
    ``git submodule add`` (a tracked directory containing its own ``.git``), without needing
    submodule/protocol machinery in the test fixture.

    Reproduces the ``benchmarks/external_repos/chalk``-style embedded-repo layout that
    crashes ``checkpoint create`` (audit #130d): the gitlink path is a real directory on
    disk that ``git ls-files`` reports as a single tracked path, never expanded.
    """
    nested = project / rel_path
    nested.mkdir(parents=True)
    _init_git_repo(nested)
    (nested / "file.txt").write_text("nested\n", encoding="utf-8")
    _git_commit_all(nested, "nested-init")
    nested_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=nested,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", f"160000,{nested_sha},{rel_path}"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    return nested


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
@requires_checkpoint_creation
def test_create_checkpoint_skips_git_submodule_without_crashing(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    (project / "tracked.py").write_text("print('hi')\n", encoding="utf-8")
    _init_git_repo(project)
    _git_commit_all(project, "init")
    _add_nested_repo_as_gitlink(project, "vendor/nested_repo")
    _git_commit_all(project, "add gitlink")

    from tensor_grep.cli import checkpoint_store

    result = checkpoint_store.create_checkpoint(str(project))

    assert result.mode == "git-worktree-snapshot"
    assert result.file_count == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
@requires_checkpoint_creation
def test_create_checkpoint_discloses_skipped_nested_repo(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    (project / "tracked.py").write_text("print('hi')\n", encoding="utf-8")
    _init_git_repo(project)
    _git_commit_all(project, "init")
    _add_nested_repo_as_gitlink(project, "vendor/nested_repo")
    _git_commit_all(project, "add gitlink")

    from tensor_grep.cli import checkpoint_store

    result = checkpoint_store.create_checkpoint(str(project))

    assert result.skipped_nested_repos == ["vendor/nested_repo"]

    metadata = checkpoint_store.load_checkpoint_metadata(result.checkpoint_id, str(project))
    assert metadata["skipped_nested_repos"] == ["vendor/nested_repo"]
    # The excluded entry must never reach `entries` -- that's what `undo_checkpoint`'s
    # pre-flight iterates, and a phantom directory entry there would choke it on undo.
    assert "vendor/nested_repo" not in metadata["entries"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
@requires_checkpoint_creation
def test_create_checkpoint_scoped_to_subdir_still_captures_all_files(tmp_path: Path) -> None:
    """Regression: checkpointing a subdirectory (not git top-level) takes the
    filesystem-snapshot path (_filesystem_snapshot_entries), which the new is_dir() gitlink
    skip in _git_snapshot_entries never touches -- it must keep capturing every file exactly
    as it did before this fix."""
    project = tmp_path / "repo"
    project.mkdir()
    source_dir = project / "src"
    source_dir.mkdir()
    (source_dir / "a.py").write_text("print('a')\n", encoding="utf-8")
    (source_dir / "b.py").write_text("print('b')\n", encoding="utf-8")
    nested_dir = source_dir / "nested"
    nested_dir.mkdir()
    (nested_dir / "c.py").write_text("print('c')\n", encoding="utf-8")
    _init_git_repo(project)
    _git_commit_all(project, "init")

    from tensor_grep.cli import checkpoint_store

    result = checkpoint_store.create_checkpoint(str(source_dir))

    assert result.mode == "filesystem-snapshot"
    assert result.file_count == 3
    metadata = checkpoint_store.load_checkpoint_metadata(result.checkpoint_id, str(source_dir))
    assert sorted(metadata["entries"].keys()) == ["a.py", "b.py", "nested/c.py"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
@requires_checkpoint_creation
def test_create_checkpoint_then_undo_is_clean_with_skipped_submodule(tmp_path: Path) -> None:
    """e2e: the excluded gitlink entry is absent from metadata, so undo_checkpoint's
    pre-flight (which iterates every metadata entry) never chokes on a phantom directory --
    and undo's restore/removal sweep must leave the nested repo itself untouched."""
    project = tmp_path / "repo"
    project.mkdir()
    tracked_file = project / "tracked.py"
    tracked_file.write_text("print('before')\n", encoding="utf-8")
    _init_git_repo(project)
    _git_commit_all(project, "init")
    _add_nested_repo_as_gitlink(project, "vendor/nested_repo")
    _git_commit_all(project, "add gitlink")

    from tensor_grep.cli import checkpoint_store

    result = checkpoint_store.create_checkpoint(str(project))
    tracked_file.write_text("print('after')\n", encoding="utf-8")

    restored = checkpoint_store.undo_checkpoint(result.checkpoint_id, str(project))

    assert restored.mode == "git-worktree-snapshot"
    assert tracked_file.read_text(encoding="utf-8") == "print('before')\n"
    assert (project / "vendor" / "nested_repo" / "file.txt").exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
@requires_checkpoint_creation
def test_create_checkpoint_does_not_skip_tracked_symlink_to_directory(tmp_path: Path) -> None:
    """The is_dir() gitlink-skip guard must not swallow a legitimately tracked SYMLINK whose
    target happens to be a directory -- git stores that as a mode-120000 blob (a normal file
    entry), not a gitlink, and it was already handled correctly by the copy loop's
    `shutil.copy2(..., follow_symlinks=False)` (copies the link itself). Only a genuine
    nested-repo directory (no .git-boundary symlink involved) should ever be skipped."""
    project = tmp_path / "repo"
    project.mkdir()
    (project / "tracked.py").write_text("print('hi')\n", encoding="utf-8")
    outside_target = tmp_path / "outside_target"
    outside_target.mkdir()
    (outside_target / "inner.txt").write_text("target content\n", encoding="utf-8")
    try:
        (project / "link_to_dir").symlink_to(outside_target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")
    _init_git_repo(project)
    _git_commit_all(project, "init")

    from tensor_grep.cli import checkpoint_store

    result = checkpoint_store.create_checkpoint(str(project))

    assert result.skipped_nested_repos == []
    assert result.file_count == 2

    snapshot = checkpoint_store._snapshot_path(project, result.checkpoint_id)
    snapshotted_link = snapshot / "link_to_dir"
    assert snapshotted_link.is_symlink()
    # audit HIGH (symlink disclosure, pre-existing contract): the snapshot must never contain
    # the out-of-root target's content under a regular file.
    for path in snapshot.rglob("*"):
        if path.is_file() and not path.is_symlink():
            assert "target content" not in path.read_text(encoding="utf-8", errors="ignore")


@requires_checkpoint_creation
def test_full_checkpoint_discovery_does_not_resurrect_retention_evicted_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_store

    monkeypatch.setenv("TG_CHECKPOINT_MAX", "1")
    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")
    ckpt_2 = checkpoint_store.create_checkpoint(str(root))

    assert ckpt_2.created_at > ckpt_1.created_at
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_2.checkpoint_id]

    scopes = checkpoint_store.discover_checkpoint_scopes(str(root), full=True)

    assert len(scopes) == 1
    assert [r.checkpoint_id for r in scopes[0].checkpoints] == [ckpt_2.checkpoint_id]
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_2.checkpoint_id]


@requires_checkpoint_creation
def test_full_checkpoint_discovery_rebuilds_missing_index_respecting_retention_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_store

    monkeypatch.setenv("TG_CHECKPOINT_MAX", "1")
    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")
    ckpt_2 = checkpoint_store.create_checkpoint(str(root))

    checkpoint_store._index_path(root).unlink()
    assert not checkpoint_store._index_path(root).exists()

    scopes = checkpoint_store.discover_checkpoint_scopes(str(root), full=True)

    assert len(scopes) == 1
    assert [r.checkpoint_id for r in scopes[0].checkpoints] == [ckpt_2.checkpoint_id]
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_2.checkpoint_id]
    assert checkpoint_store._metadata_path(root, ckpt_1.checkpoint_id).exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
def test_checkpoint_undo_last_preserves_single_file_scope_in_git_repo(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    readme = repo_dir / "README.md"
    readme.write_text("original readme\n", encoding="utf-8")
    _init_git_repo(repo_dir)
    _git_commit_all(repo_dir, "init")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(readme), "--json"])
    assert create_result.exit_code == 0
    create_payload = json.loads(create_result.stdout)
    assert create_payload["mode"] == "filesystem-snapshot"
    checkpoint_id = create_payload["checkpoint_id"]

    readme.write_text("modified readme\n", encoding="utf-8")

    undo_result = runner.invoke(app, ["checkpoint", "undo", "--last", str(readme), "--json"])

    assert undo_result.exit_code == 0, undo_result.stdout + undo_result.stderr
    restored = json.loads(undo_result.stdout)
    assert restored["checkpoint_id"] == checkpoint_id
    assert restored["mode"] == "filesystem-snapshot"
    assert readme.read_text(encoding="utf-8") == "original readme\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
@requires_checkpoint_creation
def test_checkpoint_undo_still_rejects_genuine_mode_mismatch(tmp_path: Path) -> None:
    from tensor_grep.cli import checkpoint_store

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    readme = repo_dir / "README.md"
    readme.write_text("original readme\n", encoding="utf-8")
    _init_git_repo(repo_dir)
    _git_commit_all(repo_dir, "init")

    file_ckpt = checkpoint_store.create_checkpoint(str(readme))
    readme.write_text("modified readme\n", encoding="utf-8")

    with pytest.raises(checkpoint_store.CheckpointCorruptError, match="mode"):
        checkpoint_store.undo_checkpoint(file_ckpt.checkpoint_id, str(repo_dir))
    assert readme.read_text(encoding="utf-8") == "modified readme\n"


def test_checkpoint_undo_last_on_discovered_child_scope(tmp_path: Path) -> None:
    parent_dir = tmp_path / "workspace"
    child_dir = parent_dir / "nested" / "app"
    child_dir.mkdir(parents=True)
    target = child_dir / "module.py"
    target.write_text("value = 1\n", encoding="utf-8")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(child_dir), "--json"])
    assert create_result.exit_code == 0
    checkpoint_id = json.loads(create_result.stdout)["checkpoint_id"]

    target.write_text("value = 2\n", encoding="utf-8")
    undo_result = runner.invoke(app, ["checkpoint", "undo", "--last", str(parent_dir), "--json"])

    assert undo_result.exit_code == 0
    restored = json.loads(undo_result.stdout)
    assert restored["checkpoint_id"] == checkpoint_id
    assert restored["root"] == str(child_dir.resolve())
    assert target.read_text(encoding="utf-8") == "value = 1\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
def test_checkpoint_undo_last_file_selects_matching_file_not_newer_sibling(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    a_file = repo_dir / "a.py"
    b_file = repo_dir / "b.py"
    a_file.write_text("a = 1\n", encoding="utf-8")
    b_file.write_text("b = 1\n", encoding="utf-8")
    _init_git_repo(repo_dir)
    _git_commit_all(repo_dir, "init")

    runner = CliRunner()
    create_a = runner.invoke(app, ["checkpoint", "create", str(a_file), "--json"])
    assert create_a.exit_code == 0, create_a.stdout + create_a.stderr
    a_ckpt_id = json.loads(create_a.stdout)["checkpoint_id"]
    time.sleep(0.02)

    create_b = runner.invoke(app, ["checkpoint", "create", str(b_file), "--json"])
    assert create_b.exit_code == 0, create_b.stdout + create_b.stderr

    a_file.write_text("a = 2\n", encoding="utf-8")
    b_file.write_text("b = 2\n", encoding="utf-8")

    undo_a = runner.invoke(app, ["checkpoint", "undo", "--last", str(a_file), "--json"])
    assert undo_a.exit_code == 0, undo_a.stdout + undo_a.stderr
    undo_a_payload = json.loads(undo_a.stdout)
    assert undo_a_payload["checkpoint_id"] == a_ckpt_id
    assert undo_a_payload["mode"] == "filesystem-snapshot"
    assert a_file.read_text(encoding="utf-8") == "a = 1\n"
    assert b_file.read_text(encoding="utf-8") == "b = 2\n"

    a_file.write_text("a = 3\n", encoding="utf-8")
    time.sleep(0.02)
    create_repo = runner.invoke(app, ["checkpoint", "create", str(repo_dir), "--json"])
    assert create_repo.exit_code == 0, create_repo.stdout + create_repo.stderr
    a_file.write_text("a = 4\n", encoding="utf-8")

    undo_a_again = runner.invoke(app, ["checkpoint", "undo", "--last", str(a_file), "--json"])
    assert undo_a_again.exit_code == 0, undo_a_again.stdout + undo_a_again.stderr
    undo_a_again_payload = json.loads(undo_a_again.stdout)
    assert undo_a_again_payload["checkpoint_id"] == a_ckpt_id
    assert undo_a_again_payload["mode"] == "filesystem-snapshot"
    assert a_file.read_text(encoding="utf-8") == "a = 1\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required for git checkpoint tests")
def test_checkpoint_undo_last_deleted_extensionless_file_in_git_repo(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    makefile = repo_dir / "Makefile"
    makefile.write_text("all:\n\techo ok\n", encoding="utf-8")
    _init_git_repo(repo_dir)
    _git_commit_all(repo_dir, "init")

    runner = CliRunner()
    create_result = runner.invoke(app, ["checkpoint", "create", str(makefile), "--json"])
    assert create_result.exit_code == 0, create_result.stdout + create_result.stderr
    ckpt_id = json.loads(create_result.stdout)["checkpoint_id"]

    time.sleep(0.02)
    repo_ckpt = runner.invoke(app, ["checkpoint", "create", str(repo_dir), "--json"])
    assert repo_ckpt.exit_code == 0, repo_ckpt.stdout + repo_ckpt.stderr

    makefile.unlink()
    assert not makefile.exists()

    undo_result = runner.invoke(app, ["checkpoint", "undo", "--last", str(makefile), "--json"])
    assert undo_result.exit_code == 0, undo_result.stdout + undo_result.stderr
    restored = json.loads(undo_result.stdout)
    assert restored["checkpoint_id"] == ckpt_id
    assert restored["mode"] == "filesystem-snapshot"
    assert makefile.read_text(encoding="utf-8") == "all:\n\techo ok\n"


def test_rebuild_index_refuses_symlinked_or_junctioned_checkpoints_dir(tmp_path: Path) -> None:
    from tensor_grep.cli import checkpoint_store

    root = tmp_path / "project"
    tg_dir = root / ".tensor-grep"
    tg_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_ckpt = outside / "ckpt-20260101000000-deadbeef"
    outside_ckpt.mkdir(parents=True)
    (outside_ckpt / "metadata.json").write_text(
        json.dumps({
            "version": 1,
            "checkpoint_id": "ckpt-20260101000000-deadbeef",
            "mode": "filesystem-snapshot",
            "root": str(root),
            "created_at": "2026-01-01T00:00:00+00:00",
            "file_count": 1,
            "active": True,
        }),
        encoding="utf-8",
    )

    checkpoints_link = tg_dir / "checkpoints"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(checkpoints_link))
    else:
        os.symlink(outside, checkpoints_link, target_is_directory=True)

    try:
        rebuilt = checkpoint_store._rebuild_index_from_checkpoint_metadata(root)
        assert rebuilt is None
        assert not (outside / "index.json").exists()
        assert not (outside / ".index.json.lock").exists()
        assert not (outside / ".index.json.lock.os").exists()
    finally:
        if checkpoints_link.is_symlink():
            checkpoints_link.unlink()
        elif os.path.lexists(checkpoints_link):
            os.rmdir(checkpoints_link)


@requires_checkpoint_creation
def test_missing_index_rebuild_does_not_resurrect_evicted_checkpoint_after_cap_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_store

    monkeypatch.setenv("TG_CHECKPOINT_MAX", "1")
    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")
    ckpt_2 = checkpoint_store.create_checkpoint(str(root))

    checkpoint_store._index_path(root).unlink()
    assert not checkpoint_store._index_path(root).exists()

    monkeypatch.setenv("TG_CHECKPOINT_MAX", "10")
    scopes = checkpoint_store.discover_checkpoint_scopes(str(root), full=True)

    assert len(scopes) == 1
    assert [r.checkpoint_id for r in scopes[0].checkpoints] == [ckpt_2.checkpoint_id]
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_2.checkpoint_id]
    assert ckpt_1.checkpoint_id not in {r.checkpoint_id for r in scopes[0].checkpoints}


@requires_checkpoint_creation
def test_concurrent_rebuild_during_create_does_not_duplicate_checkpoint_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_store

    root = tmp_path / "project"
    root.mkdir()
    (root / "sample.py").write_text("v1 = 1\n", encoding="utf-8")

    real_write_metadata = checkpoint_store._write_checkpoint_metadata
    rebuild_errors: list[BaseException] = []

    def write_metadata_then_concurrent_rebuild(*args, **kwargs):
        real_write_metadata(*args, **kwargs)
        entered = threading.Event()

        def run_rebuild() -> None:
            entered.set()
            try:
                checkpoint_store._rebuild_index_from_checkpoint_metadata(root)
            except BaseException as exc:  # pragma: no cover - surfaced below
                rebuild_errors.append(exc)

        worker = threading.Thread(target=run_rebuild, daemon=True)
        worker.start()
        assert entered.wait(timeout=5.0)
        worker.join(timeout=5.0)
        assert not worker.is_alive()

    monkeypatch.setattr(
        checkpoint_store, "_write_checkpoint_metadata", write_metadata_then_concurrent_rebuild
    )

    created = checkpoint_store.create_checkpoint(str(root))

    assert not rebuild_errors
    records = checkpoint_store._load_index(root)
    assert [r.checkpoint_id for r in records] == [created.checkpoint_id]


@requires_checkpoint_creation
def test_rebuild_missing_index_does_not_overwrite_index_created_before_lock_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_store

    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    checkpoint_store.create_checkpoint(str(root))
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")
    ckpt_2 = checkpoint_store.create_checkpoint(str(root))
    ckpt_2_record = next(
        r for r in checkpoint_store._load_index(root) if r.checkpoint_id == ckpt_2.checkpoint_id
    )

    checkpoint_store._index_path(root).unlink()
    assert not checkpoint_store._index_path(root).exists()

    entered_commit = threading.Event()
    allow_lock = threading.Event()
    signaled = [False]
    worker_errors: list[BaseException] = []
    real_index_lock = checkpoint_store.index_lock

    def gated_index_lock(*args, **kwargs):
        if not signaled[0]:
            signaled[0] = True
            entered_commit.set()
            assert allow_lock.wait(timeout=5.0)
        return real_index_lock(*args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "index_lock", gated_index_lock)

    def run_rebuild() -> None:
        try:
            checkpoint_store._rebuild_index_from_checkpoint_metadata(root)
        except BaseException as exc:  # pragma: no cover - surfaced below
            worker_errors.append(exc)

    worker = threading.Thread(target=run_rebuild, daemon=True)
    worker.start()
    try:
        assert entered_commit.wait(timeout=5.0)
        checkpoint_store._write_index(root, [ckpt_2_record])
    finally:
        allow_lock.set()

    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert not worker_errors
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_2.checkpoint_id]


@requires_checkpoint_creation
@pytest.mark.parametrize(
    ("payload", "max_bytes"),
    [
        (b"{bad", None),
        (b"\xff\xfe", None),
        (b"{}", None),
        (b'["ckpt-1","ckpt-2","ckpt-3","ckpt-4"]', 32),
    ],
)
def test_missing_index_rebuild_fails_closed_on_corrupt_or_oversized_evicted_tombstone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
    max_bytes: int | None,
) -> None:
    from tensor_grep.cli import checkpoint_retention, checkpoint_store

    monkeypatch.setenv("TG_CHECKPOINT_MAX", "1")
    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")
    checkpoint_store.create_checkpoint(str(root))

    checkpoint_store._index_path(root).unlink()
    tombstone_path = (
        checkpoint_store._checkpoint_storage_dir(root)
        / checkpoint_retention._EVICTED_TOMBSTONE_FILE
    )
    tombstone_path.write_bytes(payload)
    if max_bytes is not None:
        monkeypatch.setattr(checkpoint_retention, "_MAX_TOMBSTONE_BYTES", max_bytes)

    rebuilt = checkpoint_store._rebuild_index_from_checkpoint_metadata(root)

    assert rebuilt is None
    assert not checkpoint_store._index_path(root).exists()
    assert ckpt_1.checkpoint_id not in {r.checkpoint_id for r in checkpoint_store._load_index(root)}


@requires_checkpoint_creation
def test_tombstone_size_limit_aborts_before_exposing_pruned_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_retention, checkpoint_store

    monkeypatch.setenv("TG_CHECKPOINT_MAX", "1")
    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    initial_index_bytes = checkpoint_store._index_path(root).read_bytes()

    monkeypatch.setattr(checkpoint_retention, "_MAX_TOMBSTONE_BYTES", 16)
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")

    with pytest.raises(checkpoint_store.CheckpointCorruptError):
        checkpoint_store.create_checkpoint(str(root))

    assert checkpoint_store._index_path(root).read_bytes() == initial_index_bytes
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_1.checkpoint_id]


@requires_checkpoint_creation
def test_tombstone_write_failure_aborts_before_exposing_pruned_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_retention, checkpoint_store

    monkeypatch.setenv("TG_CHECKPOINT_MAX", "1")
    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    initial_index_bytes = checkpoint_store._index_path(root).read_bytes()

    def _fail_tombstone(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(checkpoint_retention, "record_evicted_checkpoint_ids", _fail_tombstone)
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")

    with pytest.raises(OSError, match="disk full"):
        checkpoint_store.create_checkpoint(str(root))

    assert checkpoint_store._index_path(root).read_bytes() == initial_index_bytes
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_1.checkpoint_id]


@requires_checkpoint_creation
def test_load_evicted_tombstone_fails_closed_on_permission_denied_and_external_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_retention, checkpoint_store
    from tensor_grep.io import confined

    fresh_root = tmp_path / "fresh_project"
    fresh_root.mkdir()
    assert checkpoint_retention.load_evicted_checkpoint_ids(fresh_root) == set()

    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    checkpoint_store.create_checkpoint(str(root))
    checkpoint_store._index_path(root).unlink()
    tombstone_path = (
        checkpoint_store._checkpoint_storage_dir(root)
        / checkpoint_retention._EVICTED_TOMBSTONE_FILE
    )
    tombstone_path.write_text('["ckpt-1"]', encoding="utf-8")

    real_lstat = os.lstat
    real_read_confined = confined.read_confined

    def _deny_lstat(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> os.stat_result:
        if Path(path) == tombstone_path:
            raise PermissionError(13, "Access is denied", str(path))
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    def _deny_read_confined(target_root: Path, path: Path, limit: int, **kwargs: object) -> bytes:
        if Path(path) == tombstone_path:
            raise PermissionError(13, "Access is denied", str(path))
        return real_read_confined(target_root, path, limit, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "lstat", _deny_lstat)
    monkeypatch.setattr(confined, "read_confined", _deny_read_confined)

    with pytest.raises(checkpoint_store.CheckpointCorruptError):
        checkpoint_retention.load_evicted_checkpoint_ids(root)
    assert checkpoint_store._rebuild_index_from_checkpoint_metadata(root) is None
    assert not checkpoint_store._index_path(root).exists()

    monkeypatch.undo()

    # Simulate a TOCTOU swap / linked tombstone detected by confined no-follow read.
    tombstone_path.write_text("[]", encoding="utf-8")

    def _linked_read_confined(target_root: Path, path: Path, limit: int, **kwargs: object) -> bytes:
        if Path(path) == tombstone_path:
            raise OSError("linked")
        return real_read_confined(target_root, path, limit, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(confined, "read_confined", _linked_read_confined)

    with pytest.raises(checkpoint_store.CheckpointCorruptError):
        checkpoint_retention.load_evicted_checkpoint_ids(root)
    assert checkpoint_store._rebuild_index_from_checkpoint_metadata(root) is None
    assert not checkpoint_store._index_path(root).exists()

    monkeypatch.undo()

    external = tmp_path / "external_tombstone.json"
    external.write_text("[]", encoding="utf-8")
    tombstone_path.unlink()
    try:
        os.symlink(external, tombstone_path)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(checkpoint_store.CheckpointCorruptError):
        checkpoint_retention.load_evicted_checkpoint_ids(root)
    assert checkpoint_store._rebuild_index_from_checkpoint_metadata(root) is None
    assert not checkpoint_store._index_path(root).exists()


@requires_checkpoint_creation
def test_commit_rebuilt_index_reloads_tombstones_under_lock_preventing_stale_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_retention, checkpoint_store

    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")
    ckpt_2 = checkpoint_store.create_checkpoint(str(root))

    checkpoint_store._index_path(root).unlink()
    assert not checkpoint_store._index_path(root).exists()

    entered_commit = threading.Event()
    allow_lock = threading.Event()
    signaled = [False]
    worker_errors: list[BaseException] = []
    rebuilt_paths: list[Path | None] = []
    real_index_lock = checkpoint_store.index_lock

    def gated_index_lock(*args: object, **kwargs: object) -> object:
        if not signaled[0]:
            signaled[0] = True
            entered_commit.set()
            assert allow_lock.wait(timeout=5.0)
        return real_index_lock(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(checkpoint_store, "index_lock", gated_index_lock)

    def run_rebuild() -> None:
        try:
            rebuilt_paths.append(checkpoint_store._rebuild_index_from_checkpoint_metadata(root))
        except BaseException as exc:  # pragma: no cover - surfaced below
            worker_errors.append(exc)

    worker = threading.Thread(target=run_rebuild, daemon=True)
    worker.start()
    try:
        assert entered_commit.wait(timeout=5.0)
        checkpoint_retention.record_evicted_checkpoint_ids(root, [ckpt_1.checkpoint_id])
    finally:
        allow_lock.set()

    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert not worker_errors
    assert rebuilt_paths == [checkpoint_store._index_path(root)]
    assert [r.checkpoint_id for r in checkpoint_store._load_index(root)] == [ckpt_2.checkpoint_id]


@requires_checkpoint_creation
def test_commit_rebuilt_index_returns_none_when_all_records_tombstoned_under_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_retention, checkpoint_store

    root = tmp_path / "project"
    root.mkdir()
    sample = root / "sample.py"
    sample.write_text("v1 = 1\n", encoding="utf-8")

    ckpt_1 = checkpoint_store.create_checkpoint(str(root))
    time.sleep(0.02)
    sample.write_text("v2 = 2\n", encoding="utf-8")
    ckpt_2 = checkpoint_store.create_checkpoint(str(root))

    checkpoint_store._index_path(root).unlink()
    assert not checkpoint_store._index_path(root).exists()

    entered_commit = threading.Event()
    allow_lock = threading.Event()
    signaled = [False]
    worker_errors: list[BaseException] = []
    rebuilt_paths: list[Path | None] = []
    real_index_lock = checkpoint_store.index_lock

    def gated_index_lock(*args: object, **kwargs: object) -> object:
        if not signaled[0]:
            signaled[0] = True
            entered_commit.set()
            assert allow_lock.wait(timeout=5.0)
        return real_index_lock(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(checkpoint_store, "index_lock", gated_index_lock)

    def run_rebuild() -> None:
        try:
            rebuilt_paths.append(checkpoint_store._rebuild_index_from_checkpoint_metadata(root))
        except BaseException as exc:  # pragma: no cover - surfaced below
            worker_errors.append(exc)

    worker = threading.Thread(target=run_rebuild, daemon=True)
    worker.start()
    try:
        assert entered_commit.wait(timeout=5.0)
        checkpoint_retention.record_evicted_checkpoint_ids(
            root, [ckpt_1.checkpoint_id, ckpt_2.checkpoint_id]
        )
    finally:
        allow_lock.set()

    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert not worker_errors
    assert rebuilt_paths == [None]
    assert not checkpoint_store._index_path(root).exists()
