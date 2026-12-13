import hashlib
from pathlib import Path

import pytest
import yaml

JOBS = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]


def test_release_depends_on_required_verdict_and_verified_packages():
    assert "ci-required" in JOBS["release"]["needs"]
    assert "validate-pypi-artifacts" in JOBS["publish-github-release-assets"]["needs"]
    steps = JOBS["publish-github-release-assets"]["steps"]
    upload = next(step for step in steps if step.get("name") == "Upload GitHub release assets")
    assert upload["with"]["draft"] is True


@pytest.mark.parametrize(
    "paths,code",
    [
        ([], True),
        (["docs/usage.md", ".claude/skills/tensor-grep/SKILL.md"], False),
        (["README.md", "src/lib.py"], True),
        (["npm/bin/tg.js"], False),
        (["unknown"], True),
        (["docs/audits/report.md"], True),
        ([".github/workflows/ci.yml"], True),
    ],
)
def test_ci_scope(paths, code):
    from scripts.ci_scope import requires_code

    assert requires_code(paths) is code


def test_pypi_inventory_requires_exact_files_and_hashes(tmp_path):
    from scripts.validate_release_version_parity import check_inventory

    wheel = tmp_path / "example.whl"
    wheel.write_bytes(b"built")
    record = {
        "filename": wheel.name,
        "digests": {"sha256": hashlib.sha256(b"built").hexdigest()},
        "yanked": False,
    }
    assert not check_inventory(tmp_path, [record])
    assert check_inventory(tmp_path, [])
    assert check_inventory(tmp_path, [record, record])
    assert check_inventory(tmp_path, [record, dict(record, filename="extra.tar.gz")])
    assert check_inventory(tmp_path, [dict(record, yanked=True)])
    wheel.write_bytes(b"different")
    assert check_inventory(tmp_path, [record])


def test_draft_must_match_the_release_tag_and_id(monkeypatch, tmp_path):
    from scripts import verify_github_release_assets as verifier

    payload = {"id": 42, "tag_name": "v1", "draft": True, "assets": []}
    monkeypatch.setattr(verifier, "_github_json", lambda url, token: payload)
    options = {
        "repo": "org/repo",
        "tag": "v1",
        "draft_id": 42,
        "token": "test",
        "local_artifacts_dir": tmp_path,
    }
    assert verifier.verify_release_assets(**options) == ["Missing release asset: CHECKSUMS.txt"]
    for key, value in [("id", 43), ("tag_name", "v2"), ("draft", False)]:
        with monkeypatch.context() as patch:
            patch.setitem(payload, key, value)
            assert verifier.verify_release_assets(**options) == [
                "Unexpected draft release identity"
            ]


def test_release_build_and_publication_order():
    assert set(JOBS["finalize-release"]["needs"]) == {
        "release",
        "publish-pypi",
        "publish-github-release-assets",
    }
    assert "finalize-release" in JOBS["publish-success-gate"]["needs"]
    assert JOBS["publish-pypi"]["environment"]["name"] == "pypi"
    builder = yaml.safe_load(
        Path(".github/workflows/build-distribution.yml").read_text(encoding="utf-8")
    )
    steps = builder["jobs"]["distribution"]["steps"]
    assert steps[0]["with"]["ref"] == "${{ github.sha }}"
    assert "smoke_test_pypi_artifacts.py" in steps[-2]["run"]
    assert "if" not in steps[-2]
    assert steps[-1]["with"]["if-no-files-found"] == "error"
    assert "ubuntu-24.04-arm" in JOBS["build-wheels-pypi"]["strategy"]["matrix"]["os"]


def test_windows_shards_partition_modules_once(monkeypatch):
    from types import SimpleNamespace

    from tests.conftest import pytest_collection_modifyitems

    names = [f"tests/test_{i}.py::test_{j}" for i in range(20) for j in range(2)]
    groups = []
    for shard in ("1", "2"):
        monkeypatch.setenv("TG_WINDOWS_SHARD", shard)
        items = [SimpleNamespace(nodeid=n, keywords={}) for n in names]
        config = SimpleNamespace(
            _gpu_available=True, hook=SimpleNamespace(pytest_deselected=lambda items: None)
        )
        pytest_collection_modifyitems(config, items)
        groups.append({item.nodeid for item in items})
    assert all(groups) and not groups[0].intersection(groups[1])
    assert groups[0] | groups[1] == set(names)
    assert not {n.split("::")[0] for n in groups[0]} & {n.split("::")[0] for n in groups[1]}
