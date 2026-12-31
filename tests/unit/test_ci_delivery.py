import hashlib
import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
JOBS = WORKFLOW["jobs"]


def test_release_depends_on_required_verdict_and_verified_packages():
    assert "ci-required" in JOBS["release"]["needs"]
    assert "validate-pypi-artifacts" in JOBS["publish-github-release-assets"]["needs"]
    steps = JOBS["publish-github-release-assets"]["steps"]
    upload = next(step for step in steps if step.get("name") == "Upload GitHub release assets")
    assert upload["with"]["draft"] is True


@pytest.mark.parametrize("job", ["publish-github-release-assets", "publish-pypi"])
def test_publishing_stops_when_the_tag_is_not_the_tested_commit(job):
    checkout, verify = JOBS[job]["steps"][:2]
    assert checkout["uses"].startswith("actions/checkout@")
    assert verify == {
        "name": "Verify checkout matches the release commit",
        "run": 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"',
    }
    assert "defaults" not in WORKFLOW.keys() | JOBS[job].keys()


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


def _shard(monkeypatch, nodeids, index, count):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tests.conftest import pytest_collection_modifyitems

    for name, value in (("TG_WINDOWS_SHARD", index), ("TG_WINDOWS_SHARD_COUNT", count)):
        monkeypatch.setenv(name, value)
    items = [SimpleNamespace(nodeid=nodeid, keywords={}) for nodeid in nodeids]
    config = SimpleNamespace(
        _gpu_available=True, hook=SimpleNamespace(pytest_deselected=lambda items: None)
    )
    pytest_collection_modifyitems(config, items)
    return [item.nodeid for item in items]


def test_windows_shards_balance_recorded_durations(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tests import conftest

    durations = tmp_path / "durations.json"
    durations.write_text(
        '{"tests/slow.py": 100, "tests/b.py": 60, "tests/c.py": 30, "tests/d.py": 30}', "utf-8"
    )
    monkeypatch.setattr(conftest, "SHARD_DURATIONS", durations)
    names = [f"tests/{name}.py::t" for name in ("b", "c", "d", "slow")]
    assert [_shard(monkeypatch, names, index, "3") for index in ("1", "2", "3")] == [
        ["tests/slow.py::t"],
        ["tests/b.py::t"],
        ["tests/c.py::t", "tests/d.py::t"],
    ]


@pytest.mark.parametrize("count", ["2", "3"])
def test_windows_shards_partition_modules_once(monkeypatch, count):
    # None of these modules is in the durations file, plus one that is.
    names = [f"tests/test_{i}.py::test_{j}" for i in range(20) for j in range(2)]
    names.append("tests/unit/test_diff_impact_tier_pins.py::test_listed")
    names += [f"{path.as_posix()}::t" for path in Path("tests").rglob("test_*.py")]
    indexes = [str(i) for i in range(1, int(count) + 1)]
    groups = [_shard(monkeypatch, names, index, count) for index in indexes]
    assert all(groups)
    assert sorted(name for group in groups for name in group) == sorted(names)
    modules = [{name.split("::")[0] for name in group} for group in groups]
    assert sum(map(len, modules)) == len(set().union(*modules))


@pytest.mark.parametrize(
    "index,count",
    [("0", "3"), ("4", "3"), ("x", "3"), ("", "3"), ("1", ""), ("1", "0"), ("1", "x")],
)
def test_windows_shard_bad_index_or_count_fails(monkeypatch, index, count):
    with pytest.raises(pytest.UsageError):
        _shard(monkeypatch, ["tests/a.py::t"], index, count)


def test_windows_shard_matrix_matches_shard_count():
    # A count above the matrix would leave a shard's tests unrun while every job passed.
    job = JOBS["test-python"]
    env = next(step for step in job["steps"] if step.get("name") == "Run Pytest")["env"]
    matrix = job["strategy"]["matrix"]
    counts = dict(re.findall(r"'([\w-]+)' && '(\d+)'", env["TG_WINDOWS_SHARD_COUNT"]))
    assert counts == {"windows-latest": "3", "ubuntu-latest": "2"}
    assert env["TG_WINDOWS_SHARD"] == "${{ matrix.os != 'macos-latest' && matrix.shard || '' }}"
    for system in ("windows-latest", "ubuntu-latest", "macos-latest"):
        excluded = [entry["shard"] for entry in matrix["exclude"] if entry["os"] == system]
        shards = [shard for shard in matrix["shard"] if shard not in excluded]
        assert shards == list(range(1, int(counts.get(system, "1")) + 1)), system
    assert "test-python" in JOBS["ci-required"]["needs"]


@pytest.mark.parametrize("system,builds", [("linux", 1), ("win32", 0)])
def test_linux_shards_build_tg_where_the_unsplit_run_had_it(monkeypatch, system, builds):
    # Later tests skip without the binary, and only one shard runs the module that builds it.
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tests import conftest

    ran = []
    monkeypatch.setattr(conftest.shutil, "which", lambda name: name)
    monkeypatch.setattr(conftest.subprocess, "run", lambda argv, **kwargs: ran.append(argv))
    monkeypatch.setenv("TG_WINDOWS_SHARD", "1")
    monkeypatch.setenv("TG_WINDOWS_SHARD_COUNT", "2")
    monkeypatch.setattr(conftest.sys, "platform", system)
    config = SimpleNamespace(
        _gpu_available=True, hook=SimpleNamespace(pytest_deselected=lambda items: None)
    )
    conftest.pytest_collection_modifyitems(config, [])
    for module in ("tests/e2e/test_a.py", conftest.TG_BUILDER):
        conftest.pytest_runtest_setup(SimpleNamespace(nodeid=f"{module}::t", config=config))
    assert not ran
    for module in ("tests/integration/test_b.py", "tests/unit/test_c.py"):
        conftest.pytest_runtest_setup(SimpleNamespace(nodeid=f"{module}::t", config=config))
    assert [argv[:2] for argv in ran] == [["cargo", "build"]] * builds
    assert Path(conftest.TG_BUILDER).is_file()


def test_linux_coverage_floor_combines_every_shard():
    job = JOBS["test-python-coverage"]
    assert job["needs"] == ["changes", "test-python"]
    assert "test-python-coverage" in JOBS["ci-required"]["needs"]
    combine = next(step for step in job["steps"] if step.get("name") == "Combine shard coverage")
    for shard in (1, 2):
        assert f"coverage-data-shard{shard}/.coverage" in combine["run"]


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
