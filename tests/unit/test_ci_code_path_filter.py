"""Check actual classification and governance, including files outside known roots."""

from pathlib import Path

import pytest

CI_WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"


@pytest.mark.parametrize(
    "path",
    [
        "src",
        "rust_core",
        "tests",
        "scripts",
        "benchmarks",
        "docs/audits",
        ".github/workflows",
        "pyproject.toml",
        ".gitignore",
        "mkdocs.yml",
    ],
)
def test_filter_watches_path(path, monkeypatch):
    monkeypatch.syspath_prepend(str(CI_WORKFLOW.parents[2] / "scripts"))
    from ci_scope import requires_code

    assert requires_code([path + "/example.md"])


def test_docs_governance_job_exists_and_is_gated_on_both_signals() -> None:
    """It must run on docs changes AND on code changes.

    Code-only is not sufficient (a docs-only PR would skip it), and docs-only is not
    sufficient either -- the 2026-08-19 audit's actual finding ran the other way: the
    PRODUCT moved to 10 parser-backed languages and three docs kept claiming 6+4. A
    code change can invalidate a doc's claim without touching a single doc file.
    """
    import yaml

    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert "docs-governance" in jobs, "the docs-governance job was removed"

    job = jobs["docs-governance"]
    assert "changes" in job["needs"], "docs-governance must consume the changes outputs"

    condition = " ".join(str(job["if"]).split())
    assert "outputs.docs" in condition, "must run when docs changed"
    assert "outputs.code" in condition, (
        "must ALSO run when code changed -- a code change can invalidate a doc claim, "
        "which is the direction the audit actually found broken"
    )

    assert "docs" in jobs["changes"]["outputs"], "the changes job must expose a docs output"


def test_static_analysis_also_runs_on_docs_changes() -> None:
    """`ruff format` formats Python inside markdown fences, so docs can break it.

    Gating Formatting & Linting on `code` alone let a docs-only PR merge a fence whose
    aligned trailing comments failed `ruff format --check --preview .` (PR #1023). The
    break then surfaced on the next unrelated CODE PR, attributing it to the wrong
    author and blocking work that had nothing to do with it.
    """
    import yaml

    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    condition = " ".join(str(workflow["jobs"]["static-analysis"]["if"]).split())
    assert "outputs.docs" in condition, (
        "Formatting & Linting must run on docs changes -- ruff formats Python blocks "
        "inside markdown, so a docs-only PR can red the formatter gate with nothing "
        "watching"
    )
    assert "outputs.code" in condition, "must still run on code changes"


def test_docs_governance_runs_the_suites_that_catch_drift() -> None:
    """Pin the suite list. A silently-shrunk list is how this gate would decay."""
    source = CI_WORKFLOW.read_text(encoding="utf-8")
    for suite in (
        "test_public_docs_governance.py",
        "test_enterprise_docs_governance.py",
        "test_skill_library_drift.py",
        "test_skill_index_sync.py",
    ):
        assert suite in source, f"docs-governance no longer runs {suite}"
