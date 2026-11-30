"""Post-confinement swap regressions for caller-named MCP file reads."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest


def _replace_with_hardlink(target: Path, outside: Path) -> Path:
    saved = target.with_name(f"{target.name}.validated")
    target.replace(saved)
    try:
        os.link(outside, target)
    except OSError as exc:
        saved.replace(target)
        pytest.skip(f"hard-link swap is unavailable: {exc}")
    return saved


def _replace_parent_with_link(parent: Path, outside: Path) -> Path:
    saved = parent.with_name(f"{parent.name}.validated")
    parent.replace(saved)
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(parent), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            saved.replace(parent)
            pytest.skip(f"junction swap is unavailable: {completed.stderr}")
    else:
        try:
            parent.symlink_to(outside, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            saved.replace(parent)
            pytest.skip(f"directory-link swap is unavailable: {exc}")
    return saved


def _remove_parent_link(parent: Path) -> None:
    if os.name == "nt":
        os.rmdir(parent)
    else:
        parent.unlink()


def _swap_after_bound_read(
    real_read: Callable[..., tuple[Path, bytes]],
    target: Path,
    replacement: Path,
) -> Callable[..., tuple[Path, bytes]]:
    swapped = False

    def read_then_swap(*args: object, **kwargs: object) -> tuple[Path, bytes]:
        nonlocal swapped
        path, content = real_read(*args, **kwargs)
        if not swapped and os.path.normcase(os.path.abspath(path)) == os.path.normcase(
            os.path.abspath(target)
        ):
            target.replace(target.with_name(f"{target.name}.bound"))
            replacement.replace(target)
            swapped = True
        return path, content

    return read_then_swap


def test_positive_control_unsafe_name_read_consumes_post_validation_leaf_swap(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli import mcp_server as _mcp_server  # noqa: F401
    from tensor_grep.cli.mcp import security

    root = tmp_path / "root"
    root.mkdir()
    source = root / "input.json"
    source.write_text('{"value":"inside"}', encoding="utf-8")
    outside = tmp_path / "outside.json"
    sentinel = b'{"outside_sentinel":"positive-control"}'
    outside.write_bytes(sentinel)

    confined = security._confine_read_path(str(source), root, label="input")
    _replace_with_hardlink(source, outside)

    assert confined.read_bytes() == sentinel


def test_confined_mcp_read_refuses_post_validation_leaf_hardlink_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server as _mcp_server  # noqa: F401
    from tensor_grep.cli.mcp import security
    from tensor_grep.cli.mcp_path_errors import PathConfinementError

    root = tmp_path / "root"
    root.mkdir()
    source = root / "input.json"
    source.write_text('{"value":"inside"}', encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"outside_sentinel":"must-not-read"}', encoding="utf-8")
    real_confine = security._confine_read_path

    def confine_then_swap(candidate: str, anchor: Path, *, label: str) -> Path:
        confined = real_confine(candidate, anchor, label=label)
        _replace_with_hardlink(source, outside)
        return confined

    monkeypatch.setattr(security, "_confine_read_path", confine_then_swap)

    with pytest.raises(PathConfinementError):
        security._read_confined_mcp_path(str(source), root, label="input", limit=4096)


def test_confined_mcp_read_refuses_post_validation_parent_redirect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server as _mcp_server  # noqa: F401
    from tensor_grep.cli.mcp import security
    from tensor_grep.cli.mcp_path_errors import PathConfinementError

    root = tmp_path / "root"
    parent = root / "nested"
    parent.mkdir(parents=True)
    source = parent / "input.json"
    source.write_text('{"value":"inside"}', encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / source.name).write_text('{"outside_sentinel":"parent-redirect"}', encoding="utf-8")
    real_confine = security._confine_read_path
    saved_parent: Path | None = None

    def confine_then_swap(candidate: str, anchor: Path, *, label: str) -> Path:
        nonlocal saved_parent
        confined = real_confine(candidate, anchor, label=label)
        saved_parent = _replace_parent_with_link(parent, outside)
        return confined

    monkeypatch.setattr(security, "_confine_read_path", confine_then_swap)
    try:
        with pytest.raises(PathConfinementError):
            security._read_confined_mcp_path(str(source), root, label="input", limit=4096)
    finally:
        if saved_parent is not None:
            _remove_parent_link(parent)
            saved_parent.replace(parent)


def test_audit_diff_uses_bound_json_after_caller_leaf_is_replaced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_audit_tools, mcp_server

    monkeypatch.chdir(tmp_path)
    previous = tmp_path / "previous.json"
    previous.write_text('{"value":"inside-safe"}', encoding="utf-8")
    current = tmp_path / "current.json"
    current.write_text('{"value":"current"}', encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside-audit.json"
    outside.write_text('{"outside_sentinel":"json-secret"}', encoding="utf-8")
    monkeypatch.setattr(
        mcp_audit_tools,
        "_read_confined_mcp_path",
        _swap_after_bound_read(
            mcp_audit_tools._read_confined_mcp_path,
            previous,
            outside,
        ),
    )

    output = mcp_server.tg_audit_diff(str(previous), str(current))
    payload = json.loads(output)

    assert payload["changed"]["value"] == {"old": "inside-safe", "new": "current"}
    assert "outside_sentinel" not in output
    assert "json-secret" not in output


def test_audit_verify_missing_file_preserves_not_found_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)

    payload = json.loads(mcp_server.tg_audit_manifest_verify("missing.json"))

    assert payload["error"]["code"] == "not_found"


def test_ruleset_scan_uses_bound_baseline_and_suppressions_after_leaf_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_ruleset_tools, mcp_server

    monkeypatch.chdir(tmp_path)
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"fingerprints":["inside-baseline"]}', encoding="utf-8")
    outside_baseline = tmp_path.parent / f"{tmp_path.name}-outside-baseline.json"
    outside_baseline.write_text('{"outside_sentinel":"baseline-secret"}', encoding="utf-8")
    suppressions = tmp_path / "suppressions.json"
    suppressions.write_text('{"entries":[],"inside":"safe"}', encoding="utf-8")
    outside_suppressions = tmp_path.parent / f"{tmp_path.name}-outside-suppressions.json"
    outside_suppressions.write_text('{"outside_sentinel":"suppressions-secret"}', encoding="utf-8")
    bound_read = _swap_after_bound_read(
        _swap_after_bound_read(
            mcp_ruleset_tools._read_confined_mcp_path,
            baseline,
            outside_baseline,
        ),
        suppressions,
        outside_suppressions,
    )
    monkeypatch.setattr(mcp_ruleset_tools, "_read_confined_mcp_path", bound_read)
    monkeypatch.setattr(
        mcp_ruleset_tools,
        "_load_inline_rule_specs",
        lambda *_args, **_kwargs: [{"language": "python"}],
    )
    captured: dict[str, object] = {}

    def fake_scan(*_args: object, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"findings": []}

    monkeypatch.setattr(mcp_server, "_run_ast_scan_payload", fake_scan)

    output = mcp_server.tg_ruleset_scan(
        inline_rules="rule",
        path=str(tmp_path),
        baseline_path=str(baseline),
        suppressions_path=str(suppressions),
    )

    assert "error" not in json.loads(output)
    assert captured["baseline_payload"] == {"fingerprints": ["inside-baseline"]}
    assert captured["suppressions_payload"] == {"entries": [], "inside": "safe"}


def test_ruleset_scan_refuses_scan_root_redirect_before_baseline_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_ruleset_tools, mcp_server

    monkeypatch.chdir(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    (scan / "baseline.json").write_text('{"fingerprints":["inside"]}', encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "baseline.json").write_text(
        '{"outside_sentinel":"anchor-swap-secret"}', encoding="utf-8"
    )
    real_confine = mcp_ruleset_tools._confine_mcp_path
    saved: Path | None = None

    def confine_then_redirect(candidate: str, *, label: str, **kwargs: object):
        nonlocal saved
        confined = real_confine(candidate, label=label, **kwargs)
        if label == "path" and saved is None:
            saved = _replace_parent_with_link(scan, outside)
        return confined

    monkeypatch.setattr(mcp_ruleset_tools, "_confine_mcp_path", confine_then_redirect)
    monkeypatch.setattr(
        mcp_ruleset_tools,
        "_load_inline_rule_specs",
        lambda *_args, **_kwargs: [{"language": "python"}],
    )
    monkeypatch.setattr(
        mcp_server,
        "_run_ast_scan_payload",
        lambda *_args, **_kwargs: pytest.fail("scan ran after its root was redirected"),
    )
    try:
        payload = json.loads(
            mcp_server.tg_ruleset_scan(
                inline_rules="rule",
                path=str(scan),
                baseline_path="baseline.json",
            )
        )
    finally:
        if saved is not None:
            _remove_parent_link(scan)
            saved.replace(scan)

    assert payload["error"]["code"] == "invalid_input"
    assert "anchor-swap-secret" not in json.dumps(payload)


def test_rewrite_apply_refuses_target_parent_redirect_before_policy_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_audit_tools, mcp_server

    monkeypatch.chdir(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    target = scan / "target.py"
    target.write_text("value = 1\n", encoding="utf-8")
    (scan / "policy.json").write_text(
        '{"version":1,"lint_cmd":null,"test_cmd":null,"on_failure":"fail"}',
        encoding="utf-8",
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / target.name).write_text("outside = True\n", encoding="utf-8")
    (outside / "policy.json").write_text(
        '{"version":1,"outside_sentinel":"policy-secret","on_failure":"fail"}',
        encoding="utf-8",
    )
    real_confine = mcp_audit_tools._confine_mcp_path
    saved: Path | None = None

    def confine_then_redirect(candidate: str, *, label: str, **kwargs: object):
        nonlocal saved
        confined = real_confine(candidate, label=label, **kwargs)
        if label == "path" and saved is None:
            saved = _replace_parent_with_link(scan, outside)
        return confined

    monkeypatch.setattr(mcp_audit_tools, "_confine_mcp_path", confine_then_redirect)
    try:
        payload = json.loads(
            mcp_server.tg_rewrite_apply(
                pattern="value = $A",
                replacement="value = $A",
                lang="python",
                path=str(target),
                policy="policy.json",
            )
        )
    finally:
        if saved is not None:
            _remove_parent_link(scan)
            saved.replace(scan)

    assert payload["error"]["code"] == "invalid_input"
    assert "policy-secret" not in json.dumps(payload)


def test_file_imports_parses_bound_source_after_caller_leaf_is_replaced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server, mcp_symbol_tools, repo_map

    monkeypatch.chdir(tmp_path)
    source = tmp_path / "consumer.py"
    source.write_text("import inside_safe_module\n", encoding="utf-8")
    (tmp_path / "inside_safe_module.py").write_text("VALUE = 1\n", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside-import.py"
    outside.write_text("import outside_sentinel_module\n", encoding="utf-8")
    monkeypatch.setattr(
        mcp_symbol_tools,
        "_read_confined_mcp_path",
        _swap_after_bound_read(
            mcp_symbol_tools._read_confined_mcp_path,
            source,
            outside,
        ),
    )
    monkeypatch.setattr(
        repo_map,
        "_infer_project_root",
        lambda *_args, **_kwargs: pytest.fail("bound source path was probed after the read"),
    )
    monkeypatch.setattr(
        repo_map,
        "_resolve_raw_import_entry",
        lambda *_args, **_kwargs: pytest.fail(
            "MCP file imports must not resolve targets through caller-named paths"
        ),
    )

    output = mcp_server.tg_file_imports(str(source))
    payload = json.loads(output)

    assert [entry["module"] for entry in payload["imports"]] == ["inside_safe_module"]
    assert payload["imports"][0]["resolved"] is None
    assert payload["imports"][0]["external"] is False
    assert payload["imports"][0]["resolution_confidence"] == 0.0
    assert payload["result_incomplete"] is True
    assert "not resolved" in payload["incomplete_reason"]
    assert "outside_sentinel_module" not in output


def test_log_classification_uses_bound_text_after_caller_leaf_is_replaced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server
    from tensor_grep.cli.mcp import ast_query

    monkeypatch.chdir(tmp_path)
    source = tmp_path / "service.log"
    source.write_text("ERROR inside_safe_marker\n", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.log"
    outside.write_text("ERROR outside_sentinel_marker\n", encoding="utf-8")
    monkeypatch.setattr(
        ast_query,
        "_read_confined_mcp_path",
        _swap_after_bound_read(
            ast_query._read_confined_mcp_path,
            source,
            outside,
        ),
    )

    output = mcp_server.tg_classify_logs(file_path=str(source))

    assert "inside_safe_marker" in output
    assert "outside_sentinel_marker" not in output


def test_policy_ruleset_evaluation_uses_bound_baseline_after_leaf_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import apply_policy, main, mcp_rewrite_tools

    target = tmp_path / "target.py"
    target.write_text("value = 1\n", encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"fingerprints":["inside-policy-baseline"]}', encoding="utf-8")
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps({
            "version": 1,
            "lint_cmd": None,
            "test_cmd": None,
            "ruleset_scan": {
                "enabled": True,
                "pack": "auth-safe",
                "language": "python",
                "baseline": baseline.name,
            },
            "on_failure": "fail",
        }),
        encoding="utf-8",
    )
    confined_policy, policy_bytes = mcp_rewrite_tools._read_confined_mcp_path(
        str(policy_path), tmp_path, label="policy", limit=1024 * 1024
    )
    confined_baseline, baseline_bytes = mcp_rewrite_tools._read_confined_mcp_path(
        baseline.name,
        confined_policy.parent,
        label="policy.ruleset_scan.baseline",
        limit=16 * 1024 * 1024,
    )
    loaded = apply_policy.load_apply_policy(
        str(confined_policy),
        allow_validation_commands=False,
        _payload=json.loads(policy_bytes),
        _baseline_input=(confined_baseline, json.loads(baseline_bytes)),
    )
    outside = tmp_path.parent / f"{tmp_path.name}-outside-policy-baseline.json"
    outside.write_text('{"outside_sentinel":"policy-secret"}', encoding="utf-8")
    baseline.replace(baseline.with_name("baseline.bound.json"))
    outside.replace(baseline)
    captured: dict[str, object] = {}

    def fake_scan(*_args: object, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"backends": ["AstBackend"], "baseline": {"new_findings": 0}}

    monkeypatch.setattr(main, "_run_ast_scan_payload", fake_scan)
    assert loaded.ruleset_scan is not None

    result = apply_policy._run_ruleset_scan_policy(loaded.ruleset_scan, target, tmp_path)

    assert result["passed"] is True
    assert captured["baseline_payload"] == {"fingerprints": ["inside-policy-baseline"]}
