"""Regression tests for outside-manifest repo root resolution and bounded change_slice (DF3-05)."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import audit_manifest, repo_map
from tensor_grep.cli.main import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_default_slice_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    # A slow runner can spend the 5s default before a slice is built, emptying it. Tests about
    # the deadline pass their own `deadline_monotonic`; the rest must not depend on the clock.
    from tensor_grep.cli import tdad_kg_ast

    monkeypatch.setattr(tdad_kg_ast, "_DEFAULT_SLICE_DEADLINE_SECONDS", 600.0)


def _write_manifest(
    path: Path, *, files: list[str], project_root: Path | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "version": 1,
        "kind": "rewrite-audit-manifest",
        "created_at": "2026-11-28T00:00:00Z",
        "lang": "python",
        "path": str(project_root) if project_root is not None else ".",
        "plan_total_edits": 1,
        "applied_edit_ids": ["edit-1"],
        "checkpoint": None,
        "validation": None,
        "files": [
            {
                "path": f,
                "edit_ids": ["edit-1"],
                "before_sha256": "a" * 64,
                "after_sha256": "b" * 64,
            }
            for f in files
        ],
        "previous_manifest_sha256": None,
    }
    canonical = {k: v for k, v in payload.items() if k not in {"manifest_sha256", "signature"}}
    payload["manifest_sha256"] = hashlib.sha256(
        json.dumps(canonical, indent=2, sort_keys=True).encode("utf-8")
    ).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _make_sample_repo(repo: Path, *, with_git: bool = True) -> None:
    if with_git:
        (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "billing.py").write_text(
        "def compute_fee(amount: int) -> int:\n    return amount + 1\n",
        encoding="utf-8",
    )
    (repo / "src" / "checkout.py").write_text(
        "from src.billing import compute_fee\n\n"
        "def run_checkout(total: int) -> int:\n    return compute_fee(total)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_billing.py").write_text(
        "from src.billing import compute_fee\n\n"
        "def test_compute_fee() -> None:\n    assert compute_fee(1) == 2\n",
        encoding="utf-8",
    )


def _make_huge_sibling(parent: Path, count: int = 250) -> Path:
    huge = parent / "huge_sibling"
    huge.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        (huge / f"unrelated_{idx:03d}.py").write_text(
            f"def unrelated_{idx}():\n    return {idx}\n",
            encoding="utf-8",
        )
    return huge


def test_outside_manifest_beside_huge_sibling_resolves_cwd_repo_and_real_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    _make_huge_sibling(outside)
    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)

    manifest_path = outside / "manifest.json"
    _write_manifest(manifest_path, files=["src/billing.py"], project_root=repo)
    bundle_path = outside / "bundle.json"

    def _forbid_full_repo_map(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("build_repo_map must not run when repo_map_cache is absent")

    monkeypatch.setattr(repo_map, "build_repo_map", _forbid_full_repo_map)
    monkeypatch.chdir(repo)

    started = time.monotonic()
    bundle = audit_manifest.create_review_bundle(
        manifest_path,
        output_path=bundle_path,
        include_change_slice=True,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 3.0
    change_slice = bundle["change_slice"]
    assert change_slice["changed_files"] == ["src/billing.py"]
    assert len(change_slice["nodes"]) >= 3
    assert len(change_slice["edges"]) >= 1
    node_ids = {node["id"] for node in change_slice["nodes"]}
    assert "file:src/billing.py" in node_ids
    assert "sym:src/billing.py::compute_fee" in node_ids
    assert any("checkout" in nid for nid in node_ids)
    assert "test:tests/test_billing.py" in node_ids
    assert not any("huge_sibling" in nid or "unrelated_" in nid for nid in node_ids)

    verified = audit_manifest.verify_review_bundle(bundle_path, require_change_slice=True)
    assert verified["valid"] is True
    assert verified["slice_digest_valid"] is True


def test_outside_manifest_non_git_cwd_with_target_files_resolves_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    _make_huge_sibling(outside, count=50)
    repo = tmp_path / "plain_repo"
    _make_sample_repo(repo, with_git=False)

    manifest_path = outside / "manifest.json"
    _write_manifest(manifest_path, files=["src/billing.py"])
    bundle_path = outside / "bundle.json"
    monkeypatch.chdir(repo)

    bundle = audit_manifest.create_review_bundle(
        manifest_path,
        output_path=bundle_path,
        include_change_slice=True,
    )
    change_slice = bundle["change_slice"]
    assert len(change_slice["nodes"]) >= 3
    assert len(change_slice["edges"]) >= 1
    assert (
        audit_manifest.verify_review_bundle(bundle_path, require_change_slice=True)["valid"] is True
    )


def test_outside_manifest_with_abs_files_resolves_common_git_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    _make_huge_sibling(outside, count=50)
    unrelated_cwd = tmp_path / "unrelated_cwd"
    unrelated_cwd.mkdir()
    repo = tmp_path / "target_repo"
    _make_sample_repo(repo, with_git=True)

    abs_target = str(repo / "src" / "billing.py")
    manifest_path = outside / "manifest.json"
    _write_manifest(manifest_path, files=[abs_target])
    bundle_path = outside / "bundle.json"
    monkeypatch.chdir(unrelated_cwd)

    bundle = audit_manifest.create_review_bundle(
        manifest_path,
        output_path=bundle_path,
        include_change_slice=True,
    )
    change_slice = bundle["change_slice"]
    assert change_slice["changed_files"] == ["src/billing.py"]
    assert len(change_slice["nodes"]) >= 3
    assert len(change_slice["edges"]) >= 1
    assert (
        audit_manifest.verify_review_bundle(bundle_path, require_change_slice=True)["valid"] is True
    )


def test_outside_manifest_falls_back_to_manifest_parent_when_no_repo_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    unrelated_cwd = tmp_path / "unrelated_cwd"
    unrelated_cwd.mkdir()
    manifest_path = outside / "manifest.json"
    manifest = _write_manifest(manifest_path, files=["src/missing.py"])
    monkeypatch.chdir(unrelated_cwd)

    root = audit_manifest._resolve_manifest_root(
        manifest_path.resolve(), manifest, allow_repo_fallback=True
    )
    assert root == outside.resolve()


def test_outside_manifest_rejects_symlink_escaping_confinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = tmp_path / "secret.py"
    secret.write_text("SECRET = 1\n", encoding="utf-8")

    cwd_dir = tmp_path / "cwd_dir"
    (cwd_dir / "src").mkdir(parents=True)
    link_file = cwd_dir / "src" / "billing.py"
    try:
        link_file.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported / not privileged on this platform")

    manifest_path = outside / "manifest.json"
    manifest = _write_manifest(manifest_path, files=["src/billing.py"])
    monkeypatch.chdir(cwd_dir)

    root = audit_manifest._resolve_manifest_root(
        manifest_path.resolve(), manifest, allow_repo_fallback=True
    )
    assert root == outside.resolve()


def test_cli_review_bundle_create_outside_manifest_passes_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    _make_huge_sibling(outside, count=100)
    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)

    manifest_path = outside / "manifest.json"
    _write_manifest(manifest_path, files=["src/billing.py"], project_root=repo)
    bundle_path = outside / "cli-bundle.json"
    monkeypatch.chdir(repo)

    res = runner.invoke(
        app,
        [
            "review-bundle",
            "create",
            "--manifest",
            str(manifest_path),
            "--output",
            str(bundle_path),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert len(payload["change_slice"]["nodes"]) >= 3
    assert len(payload["change_slice"]["edges"]) >= 1

    verify_res = runner.invoke(
        app,
        [
            "review-bundle",
            "verify",
            str(bundle_path),
            "--require-change-slice",
            "--json",
        ],
    )
    assert verify_res.exit_code == 0, verify_res.output
    assert json.loads(verify_res.stdout)["valid"] is True


def test_norm_path_preserves_dotted_filenames_and_slice_uses_exact_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import tdad_kg_ast

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    hidden_mod = repo / ".hidden_mod.py"
    hidden_mod.write_text("def hidden_fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

    assert tdad_kg_ast._norm_path(".hidden_mod.py") == ".hidden_mod.py"
    assert tdad_kg_ast._norm_path("./.hidden_mod.py") == ".hidden_mod.py"
    assert tdad_kg_ast._norm_path(".\\.hidden_mod.py") == ".hidden_mod.py"
    assert tdad_kg_ast._norm_path("..foo.py") == "..foo.py"
    assert tdad_kg_ast._norm_path(".env") == ".env"
    assert tdad_kg_ast._norm_path("/etc/passwd", repo_root=repo) == "/etc/passwd"
    assert tdad_kg_ast._norm_path(hidden_mod, repo_root=repo) == ".hidden_mod.py"

    outside = tmp_path / "outside"
    manifest_path = outside / "manifest.json"
    _write_manifest(manifest_path, files=["./.hidden_mod.py"], project_root=repo)
    bundle_path = outside / "bundle.json"
    monkeypatch.chdir(repo)

    bundle = audit_manifest.create_review_bundle(
        manifest_path, output_path=bundle_path, include_change_slice=True
    )
    change_slice = bundle["change_slice"]
    assert change_slice["changed_files"] == [".hidden_mod.py"]
    node_ids = {n["id"] for n in change_slice["nodes"]}
    assert "file:.hidden_mod.py" in node_ids
    assert "sym:.hidden_mod.py::hidden_fn" in node_ids
    assert "file:hidden_mod.py" not in node_ids


def test_outside_manifest_relative_targets_in_unrelated_git_cwd_refuses_wrong_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    unrelated_git = tmp_path / "unrelated_git"
    (unrelated_git / ".git").mkdir(parents=True)
    (unrelated_git / "src").mkdir()
    (unrelated_git / "src" / "other.py").write_text(
        "def other():\n    return 1\n", encoding="utf-8"
    )

    manifest_path = outside / "manifest.json"
    manifest = _write_manifest(manifest_path, files=["src/billing.py"])
    monkeypatch.chdir(unrelated_git)

    root = audit_manifest._resolve_manifest_root(
        manifest_path.resolve(), manifest, allow_repo_fallback=True
    )
    assert root == outside.resolve()

    bundle = audit_manifest.create_review_bundle(manifest_path, include_change_slice=True)
    node_ids = {n["id"] for n in bundle["change_slice"]["nodes"]}
    assert not any("other" in nid for nid in node_ids)
    assert bundle["change_slice"]["slice_partial"] is True
    assert "no_existing_confined_targets" in bundle["change_slice"]["omission_reasons"]


def test_outside_manifest_mixed_and_inconsistent_targets_fall_back_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    repo_a = tmp_path / "repo_a"
    _make_sample_repo(repo_a, with_git=True)
    repo_b = tmp_path / "repo_b"
    _make_sample_repo(repo_b, with_git=True)

    # Mixed relative (in repo_a) + absolute (in repo_b) while cwd is repo_a
    manifest_a = _write_manifest(
        outside / "m1.json",
        files=["src/billing.py", str(repo_b / "src" / "billing.py")],
    )
    monkeypatch.chdir(repo_a)
    assert (
        audit_manifest._resolve_manifest_root(
            (outside / "m1.json").resolve(), manifest_a, allow_repo_fallback=True
        )
        == outside.resolve()
    )

    # Two absolute targets spanning two different git repos
    unrelated_cwd = tmp_path / "plain_cwd"
    unrelated_cwd.mkdir()
    monkeypatch.chdir(unrelated_cwd)
    manifest_b = _write_manifest(
        outside / "m2.json",
        files=[str(repo_a / "src" / "billing.py"), str(repo_b / "src" / "billing.py")],
    )
    assert (
        audit_manifest._resolve_manifest_root(
            (outside / "m2.json").resolve(), manifest_b, allow_repo_fallback=True
        )
        == outside.resolve()
    )

    # Relative target paired with traversal target while cwd is repo_a
    manifest_c = _write_manifest(
        outside / "m3.json",
        files=["src/billing.py", "../secret.py"],
    )
    monkeypatch.chdir(repo_a)
    assert (
        audit_manifest._resolve_manifest_root(
            (outside / "m3.json").resolve(), manifest_c, allow_repo_fallback=True
        )
        == outside.resolve()
    )


def test_outside_manifest_nonexistent_abs_path_does_not_scan_arbitrary_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    foreign_repo = tmp_path / "foreign_repo"
    _make_sample_repo(foreign_repo, with_git=True)

    # Case 1: plain unrelated cwd, nonexistent absolute file inside foreign git repo
    plain_cwd = tmp_path / "plain_cwd"
    plain_cwd.mkdir()
    monkeypatch.chdir(plain_cwd)
    manifest_path = outside / "manifest.json"
    manifest = _write_manifest(manifest_path, files=[str(foreign_repo / "src" / "nonexistent.py")])
    root = audit_manifest._resolve_manifest_root(
        manifest_path.resolve(), manifest, allow_repo_fallback=True
    )
    assert root == outside.resolve()

    bundle = audit_manifest.create_review_bundle(manifest_path, include_change_slice=True)
    node_ids = {n["id"] for n in bundle["change_slice"]["nodes"]}
    assert not any("billing" in nid or "checkout" in nid for nid in node_ids)
    assert bundle["change_slice"]["slice_partial"] is True

    # Case 2: cwd is already a git repo, existing abs target in foreign repo must NOT jump repos
    own_repo = tmp_path / "own_repo"
    (own_repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(own_repo)
    manifest_foreign_real = _write_manifest(
        outside / "manifest2.json", files=[str(foreign_repo / "src" / "billing.py")]
    )
    root2 = audit_manifest._resolve_manifest_root(
        (outside / "manifest2.json").resolve(), manifest_foreign_real, allow_repo_fallback=True
    )
    assert root2 == outside.resolve()


def test_expired_deadline_skips_rg_and_reports_omission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from tensor_grep.cli import tdad_kg_ast

    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)

    def _forbid_popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Popen/rg must not be invoked when deadline is already expired")

    def _forbid_iter(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("_iter_repo_files must not run when deadline is already expired")

    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)
    monkeypatch.setattr(repo_map, "_iter_repo_files", _forbid_iter)

    res = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/billing.py"}]},
        root=repo,
        deadline_monotonic=time.monotonic() - 1.0,
    )
    assert res["slice_partial"] is True
    assert res["deadline_exceeded"] is True
    assert "deadline_exceeded" in res["omission_reasons"]
    assert res["slice"]["slice_partial"] is True
    assert res["slice"]["deadline_exceeded"] is True
    assert "deadline_exceeded" in res["slice"]["omission_reasons"]
    assert tdad_kg_ast.verify_change_slice_digest(res["slice"], res["slice_digest"]) is True


def test_stale_tdad_cache_never_triggers_unbounded_build_repo_map_and_bounds_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import tdad_kg_ast

    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)
    # Populate TDAD cache then mutate src/billing.py so cache fingerprint becomes stale
    tdad_kg_ast.build_tdad_dependency_map(repo, persist=True)
    (repo / "src" / "billing.py").write_text(
        "def compute_fee(amount: int) -> int:\n    return amount + 99\n",
        encoding="utf-8",
    )

    def _forbid_full_repo_map(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("build_repo_map must never run from build_change_slice_from_manifest")

    monkeypatch.setattr(repo_map, "build_repo_map", _forbid_full_repo_map)

    res = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/billing.py"}]},
        root=repo,
    )
    node_ids = {n["id"] for n in res["slice"]["nodes"]}
    assert "sym:src/billing.py::compute_fee" in node_ids
    assert "test:tests/test_billing.py" in node_ids

    # Oversized file past TENSOR_GREP_MAX_PARSE_BYTES is skipped safely without crashing
    monkeypatch.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "32")
    res_capped = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/billing.py"}]},
        root=repo,
    )
    assert not any(n["kind"] == "symbol" for n in res_capped["slice"]["nodes"])
    assert res_capped["slice_partial"] is True
    assert "unparsed_or_oversized_files" in res_capped["omission_reasons"]
    assert res_capped["slice"]["slice_partial"] is True
    assert "unparsed_or_oversized_files" in res_capped["slice"]["omission_reasons"]
    assert tdad_kg_ast.verify_change_slice_digest(res_capped["slice"], res_capped["slice_digest"])


def test_change_slice_surfaces_cap_omission_fields(tmp_path: Path) -> None:
    from tensor_grep.cli import tdad_kg_ast

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    # >20 symbols in one changed file triggers caller_symbol_cap_20
    sym_lines = "\n".join(f"def fn_{idx:02d}(x):\n    return x + {idx}\n" for idx in range(25))
    (repo / "src" / "many_syms.py").write_text(sym_lines, encoding="utf-8")
    # >64 candidate files referencing fn_00 triggers candidate_cap_64 + truncated_candidates
    for idx in range(70):
        (repo / "src" / f"ref_{idx:03d}.py").write_text(
            "from src.many_syms import fn_00\n\ndef use():\n    return fn_00(1)\n",
            encoding="utf-8",
        )

    res = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/many_syms.py"}]},
        root=repo,
        # The 5s default deadline can expire on a slow runner before the caps are reached;
        # this test is about the caps, so take the clock out of it.
        deadline_monotonic=time.monotonic() + 600.0,
    )
    assert "deadline_exceeded" not in res["omission_reasons"]
    assert res["slice_partial"] is True
    assert res["truncated_candidates"] is True
    assert "candidate_cap_64" in res["omission_reasons"]
    assert "caller_symbol_cap_20" in res["omission_reasons"]
    assert res["omitted_symbols_count"] == 5
    assert res["slice"]["slice_partial"] is True
    assert res["slice"]["truncated_candidates"] is True
    assert tdad_kg_ast.verify_change_slice_digest(res["slice"], res["slice_digest"]) is True


def test_outside_manifest_rejects_arbitrary_declared_ancestor_in_favor_of_repo_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    _make_huge_sibling(outside, count=25)
    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)
    unrelated_cwd = tmp_path / "unrelated_cwd"
    unrelated_cwd.mkdir()

    # Manifest lives in <tmp_path>/outside/manifest.json and declares <tmp_path> (an arbitrary
    # ancestor of the manifest, not `<declared_root>/.tensor-grep/audit/`).
    manifest_path = outside / "manifest.json"
    manifest = _write_manifest(manifest_path, files=["src/billing.py"], project_root=tmp_path)

    # When cwd is the real git repo containing src/billing.py, reject tmp_path and pick repo.
    monkeypatch.chdir(repo)
    resolved_with_repo_cwd = audit_manifest._resolve_manifest_root(
        manifest_path.resolve(), manifest, allow_repo_fallback=True
    )
    assert resolved_with_repo_cwd == repo.resolve()

    bundle = audit_manifest.create_review_bundle(manifest_path, include_change_slice=True)
    node_ids = {n["id"] for n in bundle["change_slice"]["nodes"]}
    assert "sym:src/billing.py::compute_fee" in node_ids
    assert not any("huge_sibling" in nid or "unrelated_" in nid for nid in node_ids)

    # When cwd is unrelated, reject tmp_path and fall back safely to outside/.
    monkeypatch.chdir(unrelated_cwd)
    resolved_with_unrelated_cwd = audit_manifest._resolve_manifest_root(
        manifest_path.resolve(), manifest, allow_repo_fallback=True
    )
    assert resolved_with_unrelated_cwd == outside.resolve()


def test_outside_manifest_rejects_parent_directory_link_pointing_at_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)
    link_to_root = repo / "link_to_root"

    created_kind: str | None = None
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_to_root), str(repo)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            created_kind = "junction"
    if created_kind is None:
        try:
            link_to_root.symlink_to(repo, target_is_directory=True)
            created_kind = "symlink"
        except (OSError, NotImplementedError):
            pytest.skip("directory symlinks/junctions not supported on this platform")

    try:
        candidate = repo.resolve() / "link_to_root" / "src" / "billing.py"
        assert (
            audit_manifest._is_confined_under(repo.resolve(), candidate, must_exist=True) is False
        )
        assert (
            audit_manifest._is_confined_under(repo.resolve(), candidate, must_exist=False) is False
        )

        manifest_path = outside / "manifest.json"
        manifest = _write_manifest(manifest_path, files=["link_to_root/src/billing.py"])
        monkeypatch.chdir(repo)
        root = audit_manifest._resolve_manifest_root(
            manifest_path.resolve(), manifest, allow_repo_fallback=True
        )
        assert root == outside.resolve()
    finally:
        if created_kind == "junction":
            subprocess.run(["cmd", "/c", "rmdir", str(link_to_root)], check=False)
        elif link_to_root.is_symlink():
            link_to_root.unlink()


def test_partial_match_one_of_two_missing_rejected_as_root_and_reported_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import tdad_kg_ast

    outside = tmp_path / "outside"
    outside.mkdir()
    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)

    manifest_path = outside / "manifest.json"
    manifest = _write_manifest(manifest_path, files=["src/billing.py", "src/missing_target.py"])
    monkeypatch.chdir(repo)

    # 1 of 2 targets missing must NOT let cwd be accepted as a coincidental root match.
    root = audit_manifest._resolve_manifest_root(
        manifest_path.resolve(), manifest, allow_repo_fallback=True
    )
    assert root == outside.resolve()

    # Even when root is explicitly the repo, partial missing targets must set slice_partial=True
    # and record missing_manifest_targets while still slicing the existing target.
    res = tdad_kg_ast.build_change_slice_from_manifest(manifest, root=repo)
    assert res["slice_partial"] is True
    assert "missing_manifest_targets" in res["omission_reasons"]
    assert "no_existing_confined_targets" not in res["omission_reasons"]
    assert res["slice"]["slice_partial"] is True
    assert "missing_manifest_targets" in res["slice"]["omission_reasons"]
    node_ids = {n["id"] for n in res["slice"]["nodes"]}
    assert "sym:src/billing.py::compute_fee" in node_ids
    assert tdad_kg_ast.verify_change_slice_digest(res["slice"], res["slice_digest"]) is True


def test_expired_deadline_skips_tdad_db_read_and_bounds_rg_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from tensor_grep.cli import tdad_kg_ast, tdad_slice_discovery

    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)
    tdad_kg_ast.build_tdad_dependency_map(repo, persist=True)

    # 1. Expired deadline at top of build_change_slice_from_manifest skips DB read completely.
    def _forbid_open_db(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("_open_tdad_db must not run when deadline is already expired")

    monkeypatch.setattr(tdad_kg_ast, "_open_tdad_db", _forbid_open_db)
    res = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/billing.py"}]},
        root=repo,
        deadline_monotonic=time.monotonic() - 1.0,
    )
    assert res["slice_partial"] is True
    assert res["deadline_exceeded"] is True
    assert "deadline_exceeded" in res["omission_reasons"]

    # 2. _discover_bounded_candidate_files never passes wait timeout > remaining deadline.
    observed_timeouts: list[float | None] = []

    class _FakeStdout:
        def readline(self, _n: int = -1) -> bytes:
            time.sleep(0.15)
            return b"src/billing.py\n"

        def close(self) -> None:
            return None

    class _FakeProc:
        stdout = _FakeStdout()
        returncode: int | None = None

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            observed_timeouts.append(timeout)
            return -9

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _FakeProc())
    fake_rg = tmp_path / "rg.exe"
    fake_rg.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "tensor_grep.cli.runtime_paths.resolve_ripgrep_binary",
        lambda: fake_rg,
    )

    _, _, hit_deadline, _ = tdad_slice_discovery._discover_bounded_candidate_files(
        repo.resolve(),
        ["compute_fee"],
        {"billing"},
        deadline=time.monotonic() + 0.12,
    )
    assert hit_deadline is True
    assert observed_timeouts and all(t is not None and 0.0 <= t <= 0.12 for t in observed_timeouts)


def test_rg_resolution_overrun_skips_popen_and_records_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from tensor_grep.cli import tdad_slice_discovery

    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)
    fake_rg = tmp_path / "rg.exe"
    fake_rg.write_text("", encoding="utf-8")

    now = [100.0]

    def _fake_monotonic() -> float:
        return now[0]

    def _slow_resolve() -> Path:
        now[0] += 0.25
        return fake_rg

    def _forbid_popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Popen must not run when resolve_ripgrep_binary consumes the budget")

    monkeypatch.setattr(tdad_slice_discovery.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(
        "tensor_grep.cli.runtime_paths.resolve_ripgrep_binary",
        _slow_resolve,
    )
    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)

    ordered, truncated, hit_deadline, unparsed = (
        tdad_slice_discovery._discover_bounded_candidate_files(
            repo.resolve(),
            ["compute_fee"],
            {"billing"},
            deadline=now[0] + 0.20,
        )
    )
    assert ordered == []
    assert truncated is False
    assert hit_deadline is True
    assert unparsed is False


def test_deadline_in_caller_loop_and_slice_sort_records_omission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import tdad_kg_ast

    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)

    # 1. Deadline expiring inside symbol deduplication / caller processing loop
    now = [1000.0]
    calls = [0]

    def _advance_on_caller_loop() -> float:
        calls[0] += 1
        # Allow manifest parsing, bounded repo map, and TDAD check, then expire in caller loop.
        if calls[0] >= 30:
            now[0] = 1005.0
        return now[0]

    monkeypatch.setattr(tdad_kg_ast.time, "monotonic", _advance_on_caller_loop)
    res_loop = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/billing.py"}]},
        root=repo,
        deadline_monotonic=1002.0,
    )
    assert res_loop["slice_partial"] is True
    assert res_loop["deadline_exceeded"] is True
    assert "deadline_exceeded" in res_loop["omission_reasons"]
    assert tdad_kg_ast.verify_change_slice_digest(res_loop["slice"], res_loop["slice_digest"])

    # 2. Deadline expiring right before final graph construction/sorting in extract_change_directed_slice
    sort_now = [2000.0]
    sort_calls = [0]

    def _advance_before_sort() -> float:
        sort_calls[0] += 1
        # Trigger past deadline once loops finish and final sorting check runs (5th monotonic check).
        if sort_calls[0] >= 5:
            sort_now[0] = 2005.0
        return sort_now[0]

    monkeypatch.setattr(tdad_kg_ast.time, "monotonic", _advance_before_sort)
    deadline_flag: list[bool] = []
    sliced = tdad_kg_ast.extract_change_directed_slice(
        ["src/billing.py"],
        [{"file": "src/billing.py", "name": "compute_fee"}],
        [],
        ["src/billing.py"],
        [],
        deadline_monotonic=2002.0,
        _deadline_hit=deadline_flag,
    )
    assert deadline_flag == [True]
    assert sliced["slice"]["nodes"] == []
    assert sliced["slice"]["edges"] == []


def test_discovery_reports_unparsed_and_oversized_candidates_in_rg_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import tdad_kg_ast, tdad_slice_discovery

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    # Keep changed file small (<= 64 bytes) so changed-file parse succeeds,
    # while a candidate caller file is oversized (> 64 bytes).
    (repo / "src" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "oversized_caller.py").write_text(
        "from src.a import f\n# " + ("x" * 200) + "\ndef call_f():\n    return f()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "64")

    # 1. With rg available, oversized matching candidate must still be flagged as unparsed/oversized.
    res_rg = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/a.py"}]},
        root=repo,
    )
    assert res_rg["slice_partial"] is True
    assert "unparsed_or_oversized_files" in res_rg["omission_reasons"]
    assert "unparsed_or_oversized_files" in res_rg["slice"]["omission_reasons"]
    assert tdad_kg_ast.verify_change_slice_digest(res_rg["slice"], res_rg["slice_digest"]) is True

    # 2. With rg unavailable (fallback _iter_repo_files), oversized candidate sets unparsed_or_oversized_files.
    monkeypatch.setattr("tensor_grep.cli.runtime_paths.resolve_ripgrep_binary", lambda: None)
    res_fallback_oversized = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/a.py"}]},
        root=repo,
    )
    assert res_fallback_oversized["slice_partial"] is True
    assert "unparsed_or_oversized_files" in res_fallback_oversized["omission_reasons"]
    assert (
        tdad_kg_ast.verify_change_slice_digest(
            res_fallback_oversized["slice"], res_fallback_oversized["slice_digest"]
        )
        is True
    )

    # 3. With fallback and an unreadable candidate (_read_confined_repo_file_bytes returning None),
    # unparsed_or_oversized_files must be reported rather than silently skipped.
    (repo / "src" / "oversized_caller.py").unlink()
    (repo / "src" / "unreadable_cand.py").write_text("def g():\n    return f()\n", encoding="utf-8")
    real_read = tdad_slice_discovery._read_confined_repo_file_bytes

    def _fail_unreadable_cand(
        resolved_root: Path, rel_path: Path, *, max_bytes: int
    ) -> bytes | None:
        if rel_path.as_posix().endswith("unreadable_cand.py"):
            return None
        return real_read(resolved_root, rel_path, max_bytes=max_bytes)

    monkeypatch.setattr(
        tdad_slice_discovery, "_read_confined_repo_file_bytes", _fail_unreadable_cand
    )
    res_fallback_unreadable = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/a.py"}]},
        root=repo,
    )
    assert res_fallback_unreadable["slice_partial"] is True
    assert "unparsed_or_oversized_files" in res_fallback_unreadable["omission_reasons"]
    assert (
        tdad_kg_ast.verify_change_slice_digest(
            res_fallback_unreadable["slice"], res_fallback_unreadable["slice_digest"]
        )
        is True
    )


def test_warm_cache_reuse_preserves_omission_reasons_and_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import prepare_service, tdad_kg_ast

    repo = tmp_path / "repo"
    _make_sample_repo(repo, with_git=True)
    cache_file = repo / ".tg_cache" / "prepare_v1" / "repo_map_cache.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text("{}", encoding="utf-8")

    warm_rm = {
        "path": str(repo),
        "files": ["src/billing.py", "src/checkout.py"],
        "tests": ["tests/test_billing.py"],
        "symbols": [
            {"file": "src/billing.py", "name": "compute_fee", "kind": "function", "line": 1}
        ],
        "imports": [],
        "partial": True,
        "symbol_cache_coverage": {
            "omitted_files": 2,
            "sample": [{"path": "src/oversized.py", "reason": "exceeds cap"}],
        },
        "omission_reasons": ["unparsed_or_oversized_files"],
    }
    warm_meta = {
        str(repo / "src" / "oversized.py"): {"oversized": True, "size": 9999999},
    }
    monkeypatch.setattr(
        prepare_service,
        "_load_warm_prepare_cache",
        lambda *_args, **_kwargs: (warm_rm, {}, warm_meta, False),
    )

    res = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/billing.py"}]},
        root=repo,
    )
    assert res["slice_partial"] is True
    assert "unparsed_or_oversized_files" in res["omission_reasons"]
    assert "omitted_files" in res["omission_reasons"]
    assert "warm_cache_truncated" in res["omission_reasons"]
    assert "unparsed_or_oversized_files" in res["slice"]["omission_reasons"]
    assert "omitted_files" in res["slice"]["omission_reasons"]
    assert tdad_kg_ast.verify_change_slice_digest(res["slice"], res["slice_digest"]) is True

    # Also verify non-partial warm_rm with only cached_file_meta oversized still marks slice_partial.
    warm_rm_meta_only = {
        "path": str(repo),
        "files": ["src/billing.py"],
        "tests": [],
        "symbols": [
            {"file": "src/billing.py", "name": "compute_fee", "kind": "function", "line": 1}
        ],
        "imports": [],
    }
    monkeypatch.setattr(
        prepare_service,
        "_load_warm_prepare_cache",
        lambda *_args, **_kwargs: (warm_rm_meta_only, {}, warm_meta, True),
    )
    res_meta_only = tdad_kg_ast.build_change_slice_from_manifest(
        {"files": [{"path": "src/billing.py"}]},
        root=repo,
    )
    assert res_meta_only["slice_partial"] is True
    assert "unparsed_or_oversized_files" in res_meta_only["omission_reasons"]


def test_rg_initial_lstat_oserror_records_unparsed_and_deadline_in_tdad_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import runtime_paths, tdad_kg_ast, tdad_slice_discovery

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    cand = repo / "src" / "vanished.py"
    cand.write_text("def x():\n    return 1\n", encoding="utf-8")

    class _FakeProc:
        def __init__(self) -> None:
            import io

            self.stdout = io.BytesIO(b"src/vanished.py\n")
            self.returncode = 0

        def poll(self) -> int | None:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: Path("rg.exe"))
    monkeypatch.setattr(Path, "is_file", lambda p: p.name == "rg.exe" or Path.exists(p))
    monkeypatch.setattr(tdad_slice_discovery.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    orig_lstat = Path.lstat

    def _boom_lstat(self: Path) -> Any:
        if self.name == "vanished.py":
            raise OSError("vanished")
        return orig_lstat(self)

    monkeypatch.setattr(Path, "lstat", _boom_lstat)
    ordered, _trunc, _dl, unparsed = tdad_slice_discovery._discover_bounded_candidate_files(
        repo,
        ["x"],
        set(),
        max_candidates=10,
        deadline=time.monotonic() + 10.0,
    )
    assert ordered == []
    assert unparsed is True

    # Verify TDAD result materialization respects deadline expiring mid-call at materialization.
    dl_hit: list[bool] = []
    ticks = iter([100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 200.0])
    monkeypatch.setattr(tdad_kg_ast.time, "monotonic", lambda: next(ticks, 200.0))
    tdad_res = tdad_kg_ast.query_tdad_tests(
        repo,
        ["src/vanished.py"],
        changed_symbols=[{"file": "src/vanished.py", "name": "x"}],
        repo_map_payload={
            "files": ["src/vanished.py", "tests/test_vanished.py"],
            "symbols": [{"file": "src/vanished.py", "name": "x"}],
            "imports": [{"file": "tests/test_vanished.py", "module": "src.vanished"}],
            "tests": ["tests/test_vanished.py"],
        },
        persist=False,
        deadline_monotonic=150.0,
        _deadline_hit=dl_hit,
    )
    assert tdad_res == []
    assert dl_hit == [True]
