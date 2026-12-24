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
def test_ci_scope(paths, code, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from ci_scope import requires_code

    assert requires_code(paths) is code


def test_pypi_inventory_requires_exact_files_and_hashes(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from validate_release_version_parity import check_inventory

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
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import verify_github_release_assets as verifier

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


def test_shard_durations_refresh_reads_junit_and_logs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from scripts.refresh_shard_durations import merge

    xml = tmp_path / "a.xml"
    xml.write_text(
        '<testsuite><testcase file="tests\\a.py" time="2"/>'
        '<testcase file="tests\\a.py" time="4"/></testsuite>',
        encoding="utf-8",
    )
    log = tmp_path / "b.log"
    log.write_text(
        "2026-01-01T00:00:00.0000000Z collecting ... collected 2 items\n"
        "2026-01-01T00:00:08.0000000Z tests/a.py::test_x PASSED [ 50%]\n"
        "2026-01-01T00:00:08.5000000Z tests/quick.py::test_y PASSED [100%]\n",
        encoding="utf-8",
    )
    assert merge([xml, log]) == {"tests/a.py": 7.0}


def test_windows_shards_balance_recorded_durations(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tests import conftest

    durations = tmp_path / "durations.json"
    durations.write_text('{"tests/slow.py": 100, "tests/b.py": 50, "tests/c.py": 50}', "utf-8")
    monkeypatch.setattr(conftest, "SHARD_DURATIONS", durations)
    groups = []
    for shard in ("1", "2"):
        monkeypatch.setenv("TG_WINDOWS_SHARD", shard)
        items = [
            SimpleNamespace(nodeid=f"tests/{n}.py::t", keywords={}) for n in ("b", "c", "slow")
        ]
        config = SimpleNamespace(
            _gpu_available=True, hook=SimpleNamespace(pytest_deselected=lambda items: None)
        )
        conftest.pytest_collection_modifyitems(config, items)
        groups.append([item.nodeid for item in items])
    assert groups == [["tests/slow.py::t"], ["tests/b.py::t", "tests/c.py::t"]]


def test_windows_shards_partition_modules_once(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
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


@pytest.mark.parametrize(
    "number,link", [("", "compare/main...automation/release"), ("17", "pull/17")]
)
def test_release_without_app_prepares_branch_and_links_pr(tmp_path, number, link):
    import os
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        pytest.skip("Release preparation runs on Linux")
    step = next(
        s for s in JOBS["release"]["steps"] if s.get("name") == "Refresh the generated release PR"
    )
    assert "secrets.GITHUB_TOKEN" in step["env"]["GH_TOKEN"]
    mock = """
    git() {
        case "$1" in
            ls-remote) echo head ;;
            rev-parse) echo candidate ;;
            -c) echo "$*" > pushed ;;
            *) return 1 ;;
        esac
    }
    gh() { [[ "$1 $2" == "pr list" ]] && echo "$NUMBER"; }
    """
    subprocess.run(
        [bash, "-c", mock + step["run"]],
        check=True,
        timeout=15,
        cwd=tmp_path,
        env={
            "APP_ID": "",
            "NUMBER": number,
            "GITHUB_SHA": "head",
            "VERSION": "1.2.3",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_STEP_SUMMARY": "summary",
            "PATH": os.environ["PATH"],
        },
    )
    assert "HEAD:refs/heads/automation/release" in (tmp_path / "pushed").read_text()
    assert link in (tmp_path / "summary").read_text()
