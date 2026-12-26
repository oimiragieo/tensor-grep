"""Run the real workflow script against a stand-in for the GitHub CLI."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
WORKFLOW = WORKFLOWS / "scheduled-run-issue.yml"
BASH = shutil.which("bash")


def _load(path: Path) -> dict:
    # BaseLoader keeps the `on` key a string; YAML 1.1 would read it as True.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_watches_every_scheduled_workflow_that_does_not_report_itself() -> None:
    scheduled = {
        workflow["name"]
        for path in WORKFLOWS.glob("*.yml")
        if path.name != "audit.yml"  # opens and closes its own issue
        and "schedule" in (workflow := _load(path))["on"]
    }
    trigger = _load(WORKFLOW)["on"]["workflow_run"]

    assert set(trigger["workflows"]) == scheduled
    job = _load(WORKFLOW)["jobs"]["report"]
    assert "github.event.workflow_run.event == 'schedule'" in job["if"]
    assert job["permissions"] == {"issues": "write"}


def test_monthly_ci_run_has_its_own_issue() -> None:
    # It tests more Python versions, so a weekly pass must not close its issue.
    ci = _load(WORKFLOWS / "ci.yml")
    monthly = ci["on"]["schedule"][-1]["cron"]
    (step,) = _load(WORKFLOW)["jobs"]["report"]["steps"]

    assert monthly == "0 6 1 * *"
    assert f"github.event.schedule == '{monthly}' && 'CI (monthly)'" in ci["run-name"]
    assert "github.event.workflow_run.display_title" in step["env"]["TITLE"]


def test_only_an_issue_opened_by_the_workflow_matches() -> None:
    (step,) = _load(WORKFLOW)["jobs"]["report"]["steps"]

    assert "--limit 1000 --json number,title,author" in step["run"]
    assert 'select(.title == env.TITLE and .author.login == "app/github-actions")' in step["run"]


@pytest.mark.skipif(sys.platform == "win32" or not BASH, reason="the workflow runs on Linux")
@pytest.mark.parametrize(
    ("conclusion", "open_issue", "expected"),
    [
        ("failure", "", "issue|create|--title|Scheduled run failing: CI|--body|"),
        ("failure", "7", "issue|comment|7|--body|"),
        ("timed_out", "", "issue|create|--title|Scheduled run failing: CI|--body|"),
        ("success", "7", "issue|close|7|--comment|"),
        ("success", "", ""),
    ],
)
def test_opens_updates_and_closes_one_issue(
    tmp_path: Path, conclusion: str, open_issue: str, expected: str
) -> None:
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/sh\nif [ "$2" = list ]; then echo "$OPEN_ISSUE"; else printf "%s|" "$@" >> "$CALLS"; fi\n'
    )
    gh.chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()
    (step,) = _load(WORKFLOW)["jobs"]["report"]["steps"]

    subprocess.run(
        [BASH, "-e", "-c", step["run"]],
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(calls),
            "OPEN_ISSUE": open_issue,
            "CONCLUSION": conclusion,
            "TITLE": "Scheduled run failing: CI",
            "RUN_URL": "https://example.invalid/run",
        },
        check=True,
        timeout=30,
    )

    sent = calls.read_text()
    assert sent.count("issue|") == bool(expected)
    assert sent.startswith(expected)
    assert not expected or "https://example.invalid/run" in sent
