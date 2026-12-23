import importlib.util
import json
import re
import sys
from pathlib import Path


def _load_module():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "triage_issue.py"
    spec = importlib.util.spec_from_file_location("triage_issue", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_bug_report_should_get_repro_and_area_labels() -> None:
    module = _load_module()
    result = module.triage_issue({
        "title": "bug: tg search --format rg crashes on Windows",
        "body": "\n".join([
            "### tensor-grep version",
            "tensor-grep 1.13.26",
            "### Command or API call",
            "tg search ERROR . --format rg",
            "### Actual behavior",
            "Traceback",
            "### Security check",
            "- [x] This report does not contain an undisclosed vulnerability, exploit, secret, credential, or private token.",
        ]),
        "labels": [{"name": "bug"}],
    })

    assert "type:bug" in result.labels
    assert "area:cli" in result.labels
    assert "area:windows" in result.labels
    assert "needs-repro" in result.labels
    assert "needs-info" in result.labels
    assert "security-review" not in result.labels


def test_security_sensitive_issue_should_not_echo_reporter_content() -> None:
    module = _load_module()
    secret_text = "API_KEY=" + "abc123"
    result = module.triage_issue({
        "title": "bug: possible token leak in logs",
        "body": f"The tool printed {secret_text}",
        "labels": [{"name": "bug"}],
    })

    assert "security-review" in result.labels
    assert "needs-private-security-review" in result.labels
    assert "manual-review" in result.labels
    assert "area:security" in result.labels
    assert "security/advisories/new" in result.comment_body
    assert secret_text not in result.comment_body


def test_feature_request_for_gpu_performance_should_require_benchmark_evidence() -> None:
    module = _load_module()
    result = module.triage_issue({
        "title": "feat: add faster GPU benchmark routing",
        "body": "\n".join([
            "### Problem",
            "GPU search setup is hard.",
            "### Proposed solution",
            "Improve native GPU benchmark routing.",
            "### Acceptance criteria",
            "- Shows correctness and speed evidence.",
            "### Security check",
            "- [x] This request does not contain an undisclosed vulnerability, exploit, secret, credential, or private token.",
        ]),
        "labels": [{"name": "enhancement"}],
    })

    assert "type:feature" in result.labels
    assert "area:gpu" in result.labels
    assert "area:performance" in result.labels
    assert "benchmark-required" in result.labels
    assert "needs-info" not in result.labels


def test_perf_issue_should_get_performance_labels_and_benchmark_gate() -> None:
    module = _load_module()
    result = module.triage_issue({
        "title": "perf: reduce public shim startup overhead",
        "body": "\n".join([
            "### Problem",
            "Cold CLI startup is slower than rg.",
            "### Proposed solution",
            "Reduce launcher overhead.",
            "### Acceptance criteria",
            "- Preserve semantic parity.",
            "- Include benchmark artifacts.",
            "### Security check",
            "- [x] This request does not contain an undisclosed vulnerability, exploit, secret, credential, or private token.",
        ]),
        "labels": [],
    })

    assert "type:feature" in result.labels
    assert "area:performance" in result.labels
    assert "area:gpu" not in result.labels
    assert "benchmark-required" in result.labels
    assert "priority:medium" in result.labels
    assert "type:question" not in result.labels


def test_cli_entrypoint_should_emit_json(tmp_path) -> None:
    event_path = tmp_path / "event.json"
    output_path = tmp_path / "triage.json"
    event_path.write_text(
        json.dumps({
            "issue": {
                "title": "docs: README typo",
                "body": "### Page or section\nREADME.md\n### What is wrong or missing?\nTypo",
                "labels": [{"name": "documentation"}],
            }
        }),
        encoding="utf-8",
    )

    module = _load_module()

    old_argv = sys.argv
    sys.argv = [
        "triage_issue.py",
        "--event-path",
        str(event_path),
        "--output",
        str(output_path),
    ]
    try:
        assert module.main() == 0
    finally:
        sys.argv = old_argv

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert "type:docs" in payload["labels"]
    assert "Automated issue triage" in payload["comment_body"]


def _bug_form_issue(description: str) -> dict[str, object]:
    """The body GitHub renders from the real bug form: one `### label` section per field."""
    root = Path(__file__).resolve().parents[2]
    form = (root / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text(encoding="utf-8")
    fields = re.findall(r"(?m)^      label: (.+)$", form)
    confirmations = re.findall(r"(?m)^        - label: (.+)$", form)
    assert "Security check" in fields and confirmations
    answers = {
        "Area": "CLI/search",
        "Command or API call": "```shell\ntg search colour .\n```",
        "Reproduction steps": f"1. {description}",
        "Actual behavior": description,
        "Security check": "\n".join(f"- [x] {line}" for line in confirmations),
    }
    body = "\n\n".join(f"### {field}\n\n{answers.get(field, '_No response_')}" for field in fields)
    return {"title": "bug: typo in output colour", "body": body, "labels": [{"name": "bug"}]}


def test_c20_e11_bug_form_boilerplate_does_not_set_areas_or_priority() -> None:
    module = _load_module()
    result = module.triage_issue(
        _bug_form_issue("The word colour is misspelt in the summary line.")
    )

    assert "area:release" not in result.labels
    assert "area:ci" not in result.labels
    assert "priority:high" not in result.labels


def test_c20_e11_release_bug_in_the_form_stays_high_priority() -> None:
    module = _load_module()
    result = module.triage_issue(
        _bug_form_issue("pip install of the 2.1.20 wheel from PyPI crashes")
    )

    assert "area:release" in result.labels
    assert "priority:high" in result.labels
