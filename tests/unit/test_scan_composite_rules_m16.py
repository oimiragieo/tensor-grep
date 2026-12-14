"""M16 (audit) regression tests: Rust `tg scan` + its Python twin dropped
composite rules (multi-pattern `any`-of / `pattern:` lists) and custom
severity/message. This module pins the PYTHON side of the fix so the loader
(`_extract_rule_member_patterns` / `_load_rule_specs_and_meta` /
`_load_inline_rule_specs`) carries the SAME member semantics as the Rust scan
core (`AstWorkflowOrchestrator::extract_rule_member_patterns`), and the scan
loops count the union by AST NODE SPAN (file, start_byte, end_byte) — the
same node matched by several members counts once, but two distinct nodes on
one line each count (F1), matching whole-config ast-grep's per-node `any`
semantics.

Rust-side coverage lives in `rust_core/src/backend_ast_workflow.rs` (CI
compiles/tests it); these tests run locally and mirror it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import ast_workflows
from tensor_grep.cli.main import _load_inline_rule_specs, app
from tensor_grep.core.result import MatchLine, SearchResult
from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner


def test_extract_rule_member_patterns_supported_shapes() -> None:
    extract = ast_workflows._extract_rule_member_patterns

    assert extract({"pattern": "alpha(x)"}) == ["alpha(x)"]
    assert extract({"pattern": ["alpha(x)", "beta(x)"]}) == ["alpha(x)", "beta(x)"]
    assert extract({"rule": {"pattern": "gamma(x)"}}) == ["gamma(x)"]
    assert extract({"rule": {"any": [{"pattern": "alpha"}, {"pattern": "beta"}]}}) == [
        "alpha",
        "beta",
    ]
    assert extract({"rule": {"any": [{"pattern": "alpha"}, {"rule": {"pattern": "beta(x)"}}]}}) == [
        "alpha",
        "beta(x)",
    ]


def test_extract_rule_member_patterns_fails_closed() -> None:
    extract = ast_workflows._extract_rule_member_patterns

    # all:/not: composite bodies need same-node semantics; dropped (None).
    assert extract({"rule": {"all": [{"pattern": "a(x)"}, {"pattern": "b(x)"}]}}) is None
    assert extract({"rule": {"not": {"pattern": "a(x)"}}}) is None
    # A pattern list with a bad member fails the whole rule closed.
    assert extract({"pattern": ["alpha(x)", 5]}) is None
    assert extract({"pattern": []}) is None
    assert extract({"rule": {"any": [{"pattern": "alpha"}, {"any": [{"pattern": "x"}]}]}}) is None
    assert extract({}) is None
    assert extract({"other": 1}) is None


def test_load_rule_specs_and_meta_carries_composite_members_and_metadata(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "composite.yml").write_text(
        "id: composite-rule\n"
        "language: python\n"
        "severity: high\n"
        "message: avoid both\n"
        "rule:\n"
        "  any:\n"
        "    - pattern: alpha\n"
        "    - pattern: beta\n",
        encoding="utf-8",
    )
    (rules_dir / "list.yml").write_text(
        "id: list-rule\nlanguage: python\npattern:\n  - gamma(x)\n  - delta(x)\n",
        encoding="utf-8",
    )
    (rules_dir / "dropped.yml").write_text(
        "id: all-rule\nlanguage: python\nrule:\n  all:\n    - pattern: a(x)\n    - pattern: b(x)\n",
        encoding="utf-8",
    )

    project_cfg = {"root_dir": str(tmp_path), "rule_dirs": ["rules"], "language": "python"}
    specs, _meta = ast_workflows._load_rule_specs_and_meta(project_cfg)  # type: ignore[arg-type]

    by_id = {spec["id"]: spec for spec in specs}
    assert set(by_id) == {"composite-rule", "list-rule"}  # all:-rule dropped (fail-closed)

    composite = by_id["composite-rule"]
    assert composite["pattern"] == "alpha"
    assert composite["patterns"] == ["alpha", "beta"]
    assert composite["severity"] == "high"
    assert composite["message"] == "avoid both"

    list_rule = by_id["list-rule"]
    assert list_rule["pattern"] == "gamma(x)"
    assert list_rule["patterns"] == ["gamma(x)", "delta(x)"]
    assert list_rule["severity"] == "warning"
    assert list_rule["message"] == ""


def test_load_inline_rule_specs_carries_composite_members() -> None:
    """F2 RED (pre-fix): `_load_inline_rule_specs` used the flat-string
    extractor, so a two-member `rule.any` returned NO pattern and the rule was
    silently dropped for `--rule` / `--inline-rules`. GREEN (post-fix): the
    same member extraction the project-config path uses carries BOTH members."""
    inline = (
        "id: comp\nlanguage: python\nrule:\n  any:\n    - pattern: alpha\n    - pattern: beta\n"
    )
    specs = _load_inline_rule_specs(inline)
    assert len(specs) == 1
    assert specs[0]["pattern"] == "alpha"
    assert specs[0].get("patterns") == ["alpha", "beta"]

    list_form = "id: list-rule\nlanguage: python\npattern:\n  - gamma(x)\n  - delta(x)\n"
    specs = _load_inline_rule_specs(list_form)
    assert len(specs) == 1
    assert specs[0]["pattern"] == "gamma(x)"
    assert specs[0].get("patterns") == ["gamma(x)", "delta(x)"]


def test_match_node_identity_uses_span_or_line_fallback() -> None:
    identity = ast_workflows._match_node_identity

    spanned = MatchLine(line_number=1, text="x", file="f.py", start_byte=3, end_byte=7)
    assert identity(spanned) == ("f.py", 3, 7)

    # Fake/line-only backends fall back to (file, -1, line).
    no_span = MatchLine(line_number=2, text="x", file="f.py")
    assert identity(no_span) == ("f.py", -1, 2)

    # Per-file searches may leave file empty; the caller supplies the fallback.
    empty_file = MatchLine(line_number=5, text="x", file="", start_byte=0, end_byte=2)
    assert identity(empty_file, fallback_file="a.py") == ("a.py", 0, 2)


def _write_project(root: Path, rule_yaml: str) -> None:
    (root / "sgconfig.yml").write_text("ruleDirs:\n  - rules\nlanguage: python\n", encoding="utf-8")
    (root / "rules").mkdir(exist_ok=True)
    (root / "rules" / "r1.yml").write_text(rule_yaml, encoding="utf-8")
    (root / "a.py").write_text("alpha(1); alpha(2)\n", encoding="utf-8")


_RULE_WITH_SEVERITY = (
    "id: r1\nlanguage: python\nseverity: high\nmessage: fresh\npattern: danger(x)\n"
)


_TEST_RUST_AST_MAC_KEY = b"\x5a" * 32


def _sign_project_cache_payload(payload: dict[str, object], mac_key: bytes) -> dict[str, object]:
    import hashlib
    import hmac

    unsigned = {k: v for k, v in payload.items() if k != "cache_mac_hex"}
    canonical = json.dumps(
        unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    signed = dict(unsigned)
    signed["cache_mac_hex"] = hmac.new(mac_key, canonical, hashlib.sha256).hexdigest()
    return signed


def _write_cache_payload(
    root: Path, extra: dict[str, object], *, sign_key: bytes | None = None
) -> None:
    cache_dir = root / ".tg_cache" / "ast"
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "project_cfg": {
            "ruleDirs": ["rules"],
            "testDirs": ["tests"],
            "language": "python",
        },
        "rule_specs": [
            {
                "id": "r1",
                "pattern": "danger(x)",
                "language": "python",
                "severity": "stale",
                "message": "stale",
            }
        ],
        "candidate_files": [],
        "test_data": [],
        "orchestration_hints": {},
        "validation_metadata": {},
    }
    payload.update(extra)
    if sign_key is not None:
        payload = _sign_project_cache_payload(payload, sign_key)
    (cache_dir / "project_data_v6.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    "extra_builder, sign_cache, expected_severity",
    [
        # Legacy schemas (no cache_schema_version, v2, or v3 timestamp-only): REBUILT from
        # source, so the fresh severity wins over the stale cache value.
        (lambda _cfg: {}, True, "high"),
        (lambda _cfg: {"cache_schema_version": 2}, True, "high"),
        (
            lambda cfg: {
                "cache_schema_version": 3,
                "config_path": str(cfg.resolve()),
                "config_sha256": __import__("hashlib").sha256(cfg.read_bytes()).hexdigest(),
            },
            True,
            "high",
        ),
        # Unsigned v4 cache must fail closed and rebuild from source.
        (
            lambda cfg: {
                "cache_schema_version": 4,
                "config_path": str(cfg.resolve()),
                "config_sha256": __import__("hashlib").sha256(cfg.read_bytes()).hexdigest(),
                "validation_metadata": {
                    "rule_files": {},
                    "test_files": {},
                    "tree_dirs": {},
                    "rule_file_sha256": {},
                    "test_file_sha256": {},
                },
            },
            False,
            "high",
        ),
        # Authenticated v4 schema with Rust project_cfg shape and matching identity:
        # served cleanly without KeyError, so "stale" wins.
        (
            lambda cfg: {
                "cache_schema_version": 4,
                "config_path": str(cfg.resolve()),
                "config_sha256": __import__("hashlib").sha256(cfg.read_bytes()).hexdigest(),
                "validation_metadata": {
                    "rule_files": {
                        str(cfg.parent / "rules" / "r1.yml"): (cfg.parent / "rules" / "r1.yml")
                        .stat()
                        .st_mtime_ns
                    },
                    "test_files": {},
                    "tree_dirs": {},
                    "rule_file_sha256": {
                        str(cfg.parent / "rules" / "r1.yml"): __import__("hashlib")
                        .sha256((cfg.parent / "rules" / "r1.yml").read_bytes())
                        .hexdigest()
                    },
                    "test_file_sha256": {},
                },
            },
            True,
            "stale",
        ),
    ],
)
def test_load_ast_project_data_schema_gate(
    tmp_path: Path, monkeypatch, extra_builder, sign_cache: bool, expected_severity: str
) -> None:
    from tensor_grep.cli import symbols_cache_auth

    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )
    _write_project(tmp_path, _RULE_WITH_SEVERITY)
    (tmp_path / ".tg_cache" / "ast").mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "sgconfig.yml"
    _write_cache_payload(
        tmp_path,
        extra_builder(cfg),
        sign_key=_TEST_RUST_AST_MAC_KEY if sign_cache else None,
    )

    project_cfg, rule_specs, _files, _test_data, _hints = ast_workflows._load_ast_project_data(
        str(cfg)
    )
    assert rule_specs[0]["severity"] == expected_severity
    assert Path(project_cfg["config_path"]).resolve() == cfg.resolve()
    assert Path(project_cfg["root_dir"]).resolve() == tmp_path.resolve()


def test_c3_f3_python_rejects_unsigned_and_unconfined_project_caches(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib

    from tensor_grep.cli import symbols_cache_auth

    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )
    outside = tmp_path / "outside.py"
    outside.write_text("danger(1)\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_project(repo, _RULE_WITH_SEVERITY)
    cfg = repo / "sgconfig.yml"

    # Even with a valid HMAC, an unconfined candidate path outside root_dir must be rejected.
    _write_cache_payload(
        repo,
        {
            "cache_schema_version": 4,
            "config_path": str(cfg.resolve()),
            "config_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(),
            "candidate_files": [str(outside.resolve())],
            "validation_metadata": {
                "rule_files": {},
                "test_files": {},
                "tree_dirs": {},
                "rule_file_sha256": {},
                "test_file_sha256": {},
            },
        },
        sign_key=_TEST_RUST_AST_MAC_KEY,
    )
    project_cfg, rule_specs, candidate_files, _tests, _hints = ast_workflows._load_ast_project_data(
        str(cfg)
    )
    assert rule_specs[0]["severity"] == "high"
    assert str(outside.resolve()) not in candidate_files
    assert Path(project_cfg["root_dir"]).resolve() == repo.resolve()


def test_c3_f3_python_live_fallback_confines_rule_and_test_dirs(tmp_path: Path) -> None:
    import subprocess
    import sys

    from tensor_grep.cli import ast_workflow_rules

    outside_dir = tmp_path / "outside_rules"
    outside_dir.mkdir()
    outside_rule = outside_dir / "escape.yml"
    outside_rule.write_text("id: escape\nlanguage: python\npattern: danger(x)\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "rules" / "nested").mkdir(parents=True)
    in_root_rule = repo / "rules" / "nested" / "ok.yml"
    in_root_rule.write_text("id: ok\nlanguage: python\npattern: alpha\n", encoding="utf-8")
    (repo / "a.py").write_text("alpha\n", encoding="utf-8")

    # 1. Parent traversal in ruleDirs / testDirs and direct _iter_yaml_files must fail closed.
    cfg = repo / "sgconfig.yml"
    cfg.write_text("ruleDirs:\n  - ../outside_rules\nlanguage: python\n", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes project root"):
        ast_workflows._load_ast_project_data(str(cfg))
    with pytest.raises(ValueError, match="escapes project root"):
        ast_workflow_rules._iter_yaml_files(repo, ["../outside_rules/escape.yml"])

    cfg.write_text(
        f"ruleDirs:\n  - rules\ntestDirs:\n  - {outside_dir.resolve().as_posix()}\nlanguage: python\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes project root"):
        ast_workflows._load_ast_project_data(str(cfg))

    # 2. Directory symlink or Windows NTFS junction escaping repo root must fail closed.
    link_dir = repo / "linked_rules"
    linked = False
    try:
        link_dir.symlink_to(outside_dir, target_is_directory=True)
        linked = True
    except OSError:
        if sys.platform == "win32":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_dir), str(outside_dir)],
                capture_output=True,
                check=False,
            )
            linked = res.returncode == 0
    if linked:
        try:
            cfg.write_text("ruleDirs:\n  - linked_rules\nlanguage: python\n", encoding="utf-8")
            with pytest.raises(ValueError, match="escapes project root"):
                ast_workflows._load_ast_project_data(str(cfg))
            with pytest.raises(ValueError, match="escapes project root"):
                ast_workflow_rules._iter_yaml_files(repo, ["linked_rules"])
        finally:
            if sys.platform == "win32" and link_dir.exists():
                subprocess.run(["cmd", "/c", "rmdir", str(link_dir)], check=False)
            elif link_dir.is_symlink():
                link_dir.unlink()

    # 3. Positive control: in-root nested subdir succeeds cleanly.
    cfg.write_text(
        "ruleDirs:\n  - rules/nested\ntestDirs: []\nlanguage: python\n", encoding="utf-8"
    )
    _pcfg, rules_ok, _cands, _tests, _hints = ast_workflows._load_ast_project_data(str(cfg))
    assert [r["id"] for r in rules_ok] == ["ok"]


def test_c3_f3_python_rule_and_test_loaders_refuse_post_enumeration_parent_swap(
    tmp_path: Path, monkeypatch
) -> None:
    import shutil
    import subprocess
    import sys

    from tensor_grep.cli import ast_workflow_rules

    outside_dir = tmp_path / "outside_swap"
    outside_dir.mkdir()
    (outside_dir / "ok.yml").write_text(
        "id: escaped-after-enum\nlanguage: python\npattern: secret(x)\n", encoding="utf-8"
    )
    (outside_dir / "t1.yml").write_text(
        "id: escaped-test\nruleId: escaped-after-enum\ninvalid:\n  - secret(1)\n",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    (repo / "rules").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    rule_path = repo / "rules" / "ok.yml"
    test_path = repo / "tests" / "t1.yml"
    rule_path.write_text("id: ok\nlanguage: python\npattern: alpha\n", encoding="utf-8")
    test_path.write_text("id: t1\nruleId: ok\ninvalid:\n  - alpha\n", encoding="utf-8")

    def _swap_dir_with_link(target_dir: Path) -> bool:
        shutil.rmtree(target_dir)
        try:
            target_dir.symlink_to(outside_dir, target_is_directory=True)
            return True
        except OSError:
            if sys.platform == "win32":
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(target_dir), str(outside_dir)],
                    capture_output=True,
                    check=False,
                )
                return res.returncode == 0
            return False

    def _cleanup_link(target_dir: Path) -> None:
        if sys.platform == "win32" and target_dir.exists():
            subprocess.run(["cmd", "/c", "rmdir", str(target_dir)], check=False)
        elif target_dir.is_symlink():
            target_dir.unlink()

    real_iter = ast_workflow_rules._iter_yaml_files

    def _iter_then_swap_rules(base_dir: Path, rel_dirs: list[str]) -> list[Path]:
        paths = real_iter(base_dir, rel_dirs)
        if not _swap_dir_with_link(repo / "rules"):
            pytest.skip("neither symlink nor junction creation available")
        return paths

    monkeypatch.setattr(ast_workflow_rules, "_iter_yaml_files", _iter_then_swap_rules)
    try:
        with pytest.raises(ValueError, match="confined read"):
            ast_workflow_rules._load_rule_specs_and_meta({
                "root_dir": str(repo),
                "rule_dirs": ["rules"],
                "language": "python",
            })
    finally:
        _cleanup_link(repo / "rules")

    def _iter_then_swap_tests(base_dir: Path, rel_dirs: list[str]) -> list[Path]:
        paths = real_iter(base_dir, rel_dirs)
        if not _swap_dir_with_link(repo / "tests"):
            pytest.skip("neither symlink nor junction creation available")
        return paths

    monkeypatch.setattr(ast_workflow_rules, "_iter_yaml_files", _iter_then_swap_tests)
    try:
        with pytest.raises(ValueError, match="confined read"):
            ast_workflow_rules._load_test_data_and_meta({
                "root_dir": str(repo),
                "test_dirs": ["tests"],
                "language": "python",
            })
    finally:
        _cleanup_link(repo / "tests")

    # Recreate rules dir with an empty-pattern rule and verify _empty_rule_ids refuses the swap.
    (repo / "rules").mkdir(parents=True, exist_ok=True)
    (repo / "rules" / "empty.yml").write_text(
        "id: local-empty\nlanguage: python\npattern: ''\n", encoding="utf-8"
    )
    (outside_dir / "empty.yml").write_text(
        "id: escaped-empty\nlanguage: python\npattern: ''\n", encoding="utf-8"
    )

    def _iter_then_swap_empty_rules(base_dir: Path, rel_dirs: list[str]) -> list[Path]:
        paths = real_iter(base_dir, rel_dirs)
        if not _swap_dir_with_link(repo / "rules"):
            pytest.skip("neither symlink nor junction creation available")
        return paths

    monkeypatch.setattr(ast_workflow_rules, "_iter_yaml_files", _iter_then_swap_empty_rules)
    try:
        with pytest.raises(ValueError, match="confined read"):
            ast_workflow_rules._empty_rule_ids({
                "root_dir": str(repo),
                "rule_dirs": ["rules"],
                "language": "python",
            })
    finally:
        _cleanup_link(repo / "rules")


def test_c3_f3_python_consumes_real_rust_written_authenticated_cache(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    from tensor_grep.cli import ast_workflow_rules

    tg_bin = (
        Path(__file__).resolve().parents[2]
        / "rust_core"
        / "target"
        / "debug"
        / ("tg.exe" if __import__("sys").platform == "win32" else "tg")
    )
    if not tg_bin.exists():
        pytest.skip(f"native binary not built at {tg_bin}")

    _write_project(tmp_path, _RULE_WITH_SEVERITY)
    (tmp_path / ".tg_cache" / "ast").mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "sgconfig.yml"
    # First scan creates `.tg_cache/ast` (bumping tmp_path dir mtime); second scan warms
    # the steady-state Rust-signed cache whose tree_dirs mtimes match disk.
    for _ in range(2):
        run = subprocess.run(
            [str(tg_bin), "scan", "--config", str(cfg)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0, run.stdout + run.stderr
    assert (tmp_path / ".tg_cache" / "ast" / "project_data_v6.json").exists()

    def _fail_rediscovery(*_args, **_kwargs):
        raise AssertionError("Python reader must hit real Rust-written HMAC cache")

    monkeypatch.setattr(ast_workflow_rules, "_load_rule_specs_and_meta", _fail_rediscovery)
    project_cfg, rule_specs, candidate_files, _tests, _hints = ast_workflows._load_ast_project_data(
        str(cfg)
    )
    assert Path(project_cfg["config_path"]).resolve() == cfg.resolve()
    assert Path(project_cfg["root_dir"]).resolve() == tmp_path.resolve()
    assert rule_specs[0]["id"] == "r1"
    assert rule_specs[0]["severity"] == "high"
    assert any(Path(f).name == "a.py" for f in candidate_files)


def test_c3_f3_python_load_ast_project_data_isolates_alternate_configs(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import os

    from tensor_grep.cli import symbols_cache_auth

    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )

    a_cfg = tmp_path / "a.yml"
    b_cfg = tmp_path / "b.yml"
    a_cfg.write_text("ruleDirs:\n  - rules_a\ntestDirs: []\nlanguage: python\n", encoding="utf-8")
    b_cfg.write_text("ruleDirs:\n  - rules_b\ntestDirs: []\nlanguage: python\n", encoding="utf-8")
    (tmp_path / "rules_a").mkdir()
    (tmp_path / "rules_b").mkdir()
    (tmp_path / "rules_a" / "r.yml").write_text(
        "id: rule-a-real\nlanguage: python\npattern: alpha(1)\n", encoding="utf-8"
    )
    (tmp_path / "rules_b" / "r.yml").write_text(
        "id: rule-b-real\nlanguage: python\npattern: beta(2)\n", encoding="utf-8"
    )
    (tmp_path / "sample.py").write_text("alpha(1)\nbeta(2)\n", encoding="utf-8")

    shared_ns = 1_700_000_000_000_000_000
    os.utime(a_cfg, ns=(shared_ns, shared_ns))
    os.utime(b_cfg, ns=(shared_ns, shared_ns))

    a_resolved = a_cfg.resolve()
    b_resolved = b_cfg.resolve()
    a_hash = hashlib.sha256(str(a_resolved).encode("utf-8")).hexdigest()[:16]
    b_hash = hashlib.sha256(str(b_resolved).encode("utf-8")).hexdigest()[:16]

    a_rule = tmp_path / "rules_a" / "r.yml"
    cache_dir = tmp_path / ".tg_cache" / "ast"
    cache_dir.mkdir(parents=True, exist_ok=True)
    a_payload = _sign_project_cache_payload(
        {
            "cache_schema_version": 4,
            "config_path": str(a_resolved),
            "config_sha256": hashlib.sha256(a_resolved.read_bytes()).hexdigest(),
            "project_cfg": {
                "ruleDirs": ["rules_a"],
                "testDirs": [],
                "language": "python",
            },
            "rule_specs": [
                {
                    "id": "rule-a-cached",
                    "pattern": "alpha(1)",
                    "language": "python",
                    "severity": "warning",
                    "message": "",
                }
            ],
            "candidate_files": [],
            "test_data": [],
            "orchestration_hints": {},
            "validation_metadata": {
                "rule_files": {str(a_rule): a_rule.stat().st_mtime_ns},
                "test_files": {},
                "tree_dirs": {},
                "rule_file_sha256": {str(a_rule): hashlib.sha256(a_rule.read_bytes()).hexdigest()},
                "test_file_sha256": {},
            },
        },
        _TEST_RUST_AST_MAC_KEY,
    )
    a_bytes = json.dumps(a_payload).encode("utf-8")
    (cache_dir / f"project_data_v6_{a_hash}.json").write_bytes(a_bytes)
    (cache_dir / f"project_data_v6_{b_hash}.json").write_bytes(a_bytes)

    _a_cfg_out, a_rules, _files, _tests, _hints = ast_workflows._load_ast_project_data(str(a_cfg))
    assert a_rules[0]["id"] == "rule-a-cached"

    _b_cfg_out, b_rules, _files_b, _tests_b, _hints_b = ast_workflows._load_ast_project_data(
        str(b_cfg)
    )
    assert b_rules[0]["id"] == "rule-b-real"


def test_load_ast_project_data_rebuild_produces_composite_members(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        "id: r1\nlanguage: python\nrule:\n  any:\n    - pattern: alpha\n    - pattern: beta\n",
    )
    _write_cache_payload(tmp_path, {})

    _project_cfg, rule_specs, _files, _test_data, _hints = ast_workflows._load_ast_project_data(
        str(tmp_path / "sgconfig.yml")
    )
    assert rule_specs[0]["pattern"] == "alpha"
    assert rule_specs[0].get("patterns") == ["alpha", "beta"]


class _SpanFakeAstBackend:
    """Mimics the ast-grep wrapper's PER-NODE MatchLines with byte spans: one
    MatchLine per text occurrence of the member pattern, with the occurrence's
    byte span -- the shape the wrapper's `search_many`/`search_project` produce
    in production (ast-grep 0.42.1 `range.byteOffset.start/end`). This lets
    the iterative-path union accounting be pinned at node granularity without a
    subprocess; the REAL subprocess arm is covered by
    `test_wrapper_real_astgrep_spans_distinct_for_same_line_matches`."""

    def search(self, file_path: str, pattern: str, config=None) -> SearchResult:
        try:
            content = Path(file_path).read_text(encoding="utf-8")
        except OSError:
            content = ""
        matches: list[MatchLine] = []
        start = 0
        while True:
            idx = content.find(pattern, start)
            if idx < 0:
                break
            matches.append(
                MatchLine(
                    line_number=1,
                    text=content,
                    file=file_path,
                    start_byte=idx,
                    end_byte=idx + len(pattern),
                )
            )
            start = idx + len(pattern)
        return SearchResult(
            matches=matches,
            total_files=1 if matches else 0,
            total_matches=len(matches),
        )


class _SpanFakeAstPipeline:
    def __init__(self, force_cpu=False, config=None):
        _ = force_cpu
        _ = config
        self._backend = _SpanFakeAstBackend()

    def get_backend(self):
        return self._backend


class _SpanFakeWrapperBackend(_SpanFakeAstBackend):
    """F3: named `AstGrepWrapperBackend` so composite routing treats it as the
    ast-grep wrapper; per-member `search_many` carries the span-bearing
    MatchLines through the real wrapper branch of the scan loops. Directory
    paths are expanded exactly like the real wrapper's (rglob over files)."""

    def is_available(self) -> bool:
        return True

    def search_many(self, file_paths, pattern, config=None) -> SearchResult:
        total = 0
        all_matches: list[MatchLine] = []
        matched_files: list[str] = []
        expanded_paths: list[str] = []
        for file_path in file_paths:
            candidate = Path(file_path)
            if candidate.is_dir():
                expanded_paths.extend(
                    str(path) for path in sorted(candidate.rglob("*")) if path.is_file()
                )
            else:
                expanded_paths.append(file_path)
        for file_path in expanded_paths:
            result = self.search(file_path, pattern, config=config)
            total += result.total_matches
            all_matches.extend(result.matches)
            if result.total_matches > 0:
                matched_files.append(file_path)
        return SearchResult(
            matches=all_matches,
            matched_file_paths=matched_files,
            total_files=len(matched_files),
            total_matches=total,
        )

    def search_project(self, root_path, config_path):
        return {}


_SpanFakeWrapperBackend.__name__ = "AstGrepWrapperBackend"


def test_wrapper_real_astgrep_spans_distinct_for_same_line_matches(
    tmp_path: Path, monkeypatch
) -> None:
    """F1 (b) REAL production-parsing arm: drive the ACTUAL ast-grep 0.42.1
    subprocess (the same code path `search_many` uses) and assert the byte
    spans are populated AND distinct for two same-line matches. RED (round-2
    code): `range.start.index` does not exist on the real wire
    (`range.byteOffset.start/end` does), so both matches were spanless and
    collapsed to one identity."""
    from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend

    backend = AstGrepWrapperBackend()
    if not backend.is_available():
        pytest.skip("ast-grep binary not available in this environment")

    file_path = tmp_path / "sample.py"
    file_path.write_text("alpha(1); alpha(2)\n", encoding="utf-8")

    result = backend.search(str(file_path), "alpha")
    spans = {(m.start_byte, m.end_byte) for m in result.matches if m.start_byte is not None}
    assert spans == {(0, 5), (10, 15)}, f"real ast-grep spans: {spans}"


def test_native_ast_backend_counts_distinct_same_line_nodes_by_span(
    tmp_path: Path,
) -> None:
    """F2 (b) verification: the native tree-sitter path counts DISTINCT
    same-line nodes. Pre-fix it indexed/collapsed by LINE, so the two `call`
    nodes in `alpha(1); alpha(2)` on one line counted ONE; post-fix the
    node-type index and the query-capture path both dedupe by NODE SPAN and
    report (0,8) and (10,18)."""
    from tensor_grep.backends.ast_backend import AstBackend

    backend = AstBackend()
    if not backend.is_available():
        pytest.skip("tree-sitter grammars not available in this environment")

    file_path = tmp_path / "sample.py"
    file_path.write_text("alpha(1); alpha(2)\n", encoding="utf-8")

    # Node-type index path (pattern = node TYPE).
    result = backend.search(str(file_path), "call")
    spans = sorted((m.start_byte, m.end_byte) for m in result.matches)
    assert spans == [(0, 8), (10, 18)], f"node-type path spans: {spans}"

    # Query-capture path (s-expression) — same-line suppression removed.
    result = backend.search(str(file_path), "(call)")
    spans = sorted((m.start_byte, m.end_byte) for m in result.matches)
    assert spans == [(0, 8), (10, 18)], f"capture path spans: {spans}"


def test_legacy_result_cache_without_format_is_treated_as_miss(
    tmp_path: Path,
) -> None:
    """F2 (a): a legacy result-cache payload (no `format` discriminator, line
    numbers only) must be treated as a MISS — a cache hit would undercount
    distinct same-line nodes for composite-rule span accounting."""
    import json as _json

    from tensor_grep.backends.ast_backend import AstBackend

    backend = AstBackend()
    file_path = tmp_path / "sample.py"
    file_path.write_text("alpha(1); alpha(2)\n", encoding="utf-8")
    cache_path = backend._get_result_cache_path(str(file_path), "python", "call")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        _json.dumps({
            "file_signature": list(backend._build_file_signature(str(file_path))),
            "total_files": 1,
            "total_matches": 1,
            "matches": [{"line_number": 1, "text": "alpha(1); alpha(2)", "file": str(file_path)}],
        }),
        encoding="utf-8",
    )
    assert backend._load_persistent_cached_result(str(file_path), "python", "call") is None, (
        "legacy spanless result cache must be rejected"
    )


def test_result_cache_round_trips_spans(tmp_path: Path) -> None:
    """F2 (a): freshly-written result caches carry the node spans AND the
    format discriminator, so a disk cache hit preserves node identity."""
    from tensor_grep.backends.ast_backend import _RESULT_CACHE_FORMAT, AstBackend

    if not AstBackend().is_available():
        pytest.skip("tree-sitter grammars not available in this environment")

    file_path = tmp_path / "sample.py"
    file_path.write_text("alpha(1); alpha(2)\n", encoding="utf-8")

    backend = AstBackend()
    AstBackend._clear_shared_caches()
    first = backend.search(str(file_path), "call")
    spans = sorted((m.start_byte, m.end_byte) for m in first.matches)
    assert spans == [(0, 8), (10, 18)]

    payload = json.loads(
        backend._get_result_cache_path(str(file_path), "python", "call").read_text(encoding="utf-8")
    )
    assert payload.get("format") == _RESULT_CACHE_FORMAT
    assert payload["matches"][0]["start_byte"] == 0
    assert payload["matches"][0]["end_byte"] == 8

    # Fresh instance, in-memory caches cleared: the current-format disk cache is
    # served and keeps the spans.
    AstBackend._clear_shared_caches()
    second = AstBackend().search(str(file_path), "call")
    assert sorted((m.start_byte, m.end_byte) for m in second.matches) == [(0, 8), (10, 18)]


def test_rule_backend_selection_is_member_aware() -> None:
    """F3 unit RED (pre-fix): selection used only `rule["pattern"]` (the FIRST
    member), so a mixed composite (bare `alpha` + DSL `alpha(1)`) was hinted
    native and misrouted. GREEN (post-fix): any non-native member forces the
    ast-grep wrapper; all-native composites and single rules keep the legacy
    decisions."""
    select = ast_workflows._select_ast_backend_name_for_rule

    assert select({"pattern": "alpha", "patterns": ["alpha", "alpha(1)"]}, "python") == (
        "AstGrepWrapperBackend"
    )
    assert select({"pattern": "alpha", "patterns": ["alpha", "beta"]}, "python") == "AstBackend"
    assert select({"pattern": "alpha", "patterns": ["alpha(1)", "beta"]}, "python") == (
        "AstGrepWrapperBackend"
    )
    assert select({"pattern": "alpha(1)"}, "python") == "AstGrepWrapperBackend"
    assert select({"pattern": "alpha"}, "python") == "AstBackend"
    assert select({"pattern": "(call)"}, "python") == "AstBackend"


def test_orchestration_hint_for_mixed_composite_is_wrapper() -> None:
    """F3: the orchestration hints (consumed by the default `tg scan` path)
    must name the wrapper for a mixed-shape composite, never a backend that
    serves only the first member."""
    hints = ast_workflows._precompute_orchestration_hints(
        {"language": "python"},
        [
            {
                "id": "mixed",
                "pattern": "alpha",
                "patterns": ["alpha", "alpha(1)"],
                "language": "python",
            }
        ],
        [],
    )
    assert hints["backend_hints"]["mixed"] == "AstGrepWrapperBackend"


def test_scan_mixed_shape_composite_routes_to_wrapper_and_counts_3(
    monkeypatch, tmp_path: Path
) -> None:
    """F3 CLI-level: a default `tg scan` of a mixed-shape composite (bare
    `alpha` + DSL `alpha(1)`) must route to the AST-GREP path (both members
    scanned) and count the three distinct nodes — the ast-grep `any` count.
    RED (pre-fix): the first member's native hint would have routed this to
    tree-sitter, which cannot serve `alpha(1)`'s DSL."""

    records: list[str] = []
    original_search_many = _SpanFakeWrapperBackend.search_many

    def recording_search_many(self, file_paths, pattern, config=None):
        records.append(pattern)
        return original_search_many(self, file_paths, pattern, config=config)

    _SpanFakeWrapperBackend.search_many = recording_search_many
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend", _SpanFakeWrapperBackend
    )
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    try:
        runner = CliRunner()
        monkeypatch.chdir(tmp_path)
        Path("a.py").write_text("alpha(1); alpha(2)\n", encoding="utf-8")
        Path("b.py").write_text("ok\n", encoding="utf-8")
        inline = (
            "id: mixed\n"
            "language: python\n"
            "rule:\n"
            "  any:\n"
            "    - pattern: alpha\n"
            "    - pattern: 'alpha(1)'\n"
        )
        result = runner.invoke(app, ["scan", "--inline-rules", inline, "--path", "."])
    finally:
        _SpanFakeWrapperBackend.search_many = original_search_many

    assert result.exit_code == 0
    assert records == ["alpha", "alpha(1)"], f"members scanned via wrapper: {records}"
    assert "[scan] rule=mixed lang=python matches=3 files=1" in result.output
    assert "backends=AstGrepWrapperBackend" in result.output


def test_scan_project_composite_any_rule_counts_span_union(monkeypatch, tmp_path: Path) -> None:
    """F1 three-arm parity (Python iterative arm, node-granular): the fixture
    `alpha(1); alpha(2)` with members `alpha` + `alpha(1)` contains THREE
    distinct AST nodes (two identifier nodes, one call node) on ONE line.
    Whole-config ast-grep counts 3; the iterative path (scan_paths given, so
    project fast path is off) must too. The mixed composite is routed to the
    ast-grep wrapper (F3), driven here by the span-bearing wrapper fake; the
    REAL production-parsing arms are `test_wrapper_real_astgrep_spans...`
    (wrapper subprocess) and the Rust scan-core test (CI). Round-1 RED pinned 1
    (line-identity); round-3 GREEN pins 3 (span-identity on the real wire)."""

    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend", _SpanFakeWrapperBackend
    )
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    Path("sgconfig.yml").write_text("ruleDirs:\n  - rules\nlanguage: python\n", encoding="utf-8")
    Path("rules").mkdir()
    Path("rules/composite.yml").write_text(
        "id: composite-rule\n"
        "language: python\n"
        "rule:\n"
        "  any:\n"
        "    - pattern: alpha\n"
        "    - pattern: 'alpha(1)'\n",
        encoding="utf-8",
    )
    # Scan root is a src/ subdir so the rules/config YAML (which contain
    # the literal member strings) are NOT scanned by the wrapper fake.
    Path("src").mkdir()
    Path("src/a.py").write_text("alpha(1); alpha(2)\n", encoding="utf-8")
    Path("src/b.py").write_text("ok\n", encoding="utf-8")

    # Positional scan path turns the project fast path OFF so the iterative
    # wrapper member loop (the code under test) runs.
    result = runner.invoke(app, ["scan", "--config", "sgconfig.yml", "src"])

    assert result.exit_code == 0
    assert "[scan] rule=composite-rule lang=python matches=3 files=1" in result.output
    assert "Scan completed. rules=1 matched_rules=1 total_matches=3" in result.output


def test_scan_inline_rules_composite_members_are_scanned(monkeypatch, tmp_path: Path) -> None:
    """F2 loop-level RED (pre-fix): `--inline-rules` dropped the composite rule
    at load (no spec -> no rules -> exit 1). GREEN (post-fix): both members are
    loaded AND scanned; two distinct nodes on one line each count."""
    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _SpanFakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    Path("a.py").write_text("alpha(1); beta(2)\n", encoding="utf-8")
    Path("b.py").write_text("ok\n", encoding="utf-8")
    inline = (
        "id: comp\nlanguage: python\nrule:\n  any:\n    - pattern: alpha\n    - pattern: beta\n"
    )

    result = runner.invoke(app, ["scan", "--inline-rules", inline, "--path", "."])

    assert result.exit_code == 0
    assert "[scan] rule=comp lang=python matches=2 files=1" in result.output
    assert "Scan completed. rules=1 matched_rules=1 total_matches=2" in result.output


def test_scan_project_composite_any_rule_json_carries_severity_and_message(
    monkeypatch, tmp_path: Path
) -> None:
    """F1 loop-level RED: pre-fix the composite rule was dropped (no finding at
    all); post-fix the finding carries the rule's custom severity/message. Uses
    the plain fake (no spans) to also pin the (file, -1, line) fallback."""
    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    Path("sgconfig.yml").write_text("ruleDirs:\n  - rules\nlanguage: python\n", encoding="utf-8")
    Path("rules").mkdir()
    Path("rules/composite.yml").write_text(
        "id: composite-rule\n"
        "language: python\n"
        "severity: high\n"
        "message: avoid both\n"
        "rule:\n"
        "  any:\n"
        "    - pattern: alpha\n"
        "    - pattern: beta\n",
        encoding="utf-8",
    )
    Path("a.py").write_text("alpha(1)\n", encoding="utf-8")

    result = runner.invoke(app, ["scan", "--config", "sgconfig.yml", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["total_matches"] == 1
    finding = payload["findings"][0]
    assert finding["rule_id"] == "composite-rule"
    assert finding["severity"] == "high"
    assert finding["message"] == "avoid both"
    assert finding["files"] == ["a.py"]


def test_c3_f4_python_test_command_evaluates_composite_rule_members_batched_and_unbatched(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    class _BatchedFakeWrapper(_SpanFakeWrapperBackend):
        search_many_calls = 0

        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            type(self).search_many_calls += 1
            return super().search_many(file_paths, pattern, config=config)

    _BatchedFakeWrapper.__name__ = "AstGrepWrapperBackend"

    class _UnbatchedFakeWrapper(_SpanFakeAstBackend):
        def is_available(self) -> bool:
            return True

    _UnbatchedFakeWrapper.__name__ = "AstGrepWrapperBackend"

    def _run_mode(wrapper_cls, mode_dir: Path) -> None:
        monkeypatch.setattr(
            "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend", wrapper_cls
        )
        mode_dir.mkdir(parents=True, exist_ok=True)
        (mode_dir / "sgconfig.yml").write_text(
            "ruleDirs:\n  - rules\ntestDirs:\n  - tests\nlanguage: python\n",
            encoding="utf-8",
        )
        (mode_dir / "rules").mkdir()
        (mode_dir / "tests").mkdir()
        (mode_dir / "rules" / "calls.yml").write_text(
            "id: calls\n"
            "language: python\n"
            "rule:\n"
            "  any:\n"
            "    - pattern: 'alpha()'\n"
            "    - pattern: 'beta()'\n",
            encoding="utf-8",
        )
        (mode_dir / "tests" / "t1.yml").write_text(
            "id: t1\n"
            "ruleId: calls\n"
            "valid:\n  - 'gamma()'\n"
            "invalid:\n  - 'alpha()'\n  - 'beta()'\n  - |\n    alpha()\n    beta()\n",
            encoding="utf-8",
        )
        code = ast_workflows.test_command(str(mode_dir / "sgconfig.yml"))
        cap = capsys.readouterr()
        assert code == 0, cap.out + cap.err
        assert "All tests passed. cases=4" in cap.out

        (mode_dir / "tests" / "t1.yml").write_text(
            "id: t1\nruleId: calls\nvalid:\n  - 'beta()'\n",
            encoding="utf-8",
        )
        code_fail = ast_workflows.test_command(str(mode_dir / "sgconfig.yml"))
        cap_fail = capsys.readouterr()
        assert code_fail == 1
        assert "expected no match, got match" in cap_fail.err
        assert "cases=1 failures=1" in cap_fail.err

    _run_mode(_BatchedFakeWrapper, tmp_path / "batched")
    _run_mode(_UnbatchedFakeWrapper, tmp_path / "unbatched")

    # Positive controls: single-pattern rule uses 1 search_many call; empty-pattern rule fails cleanly.
    ctrl = tmp_path / "control"
    ctrl.mkdir()
    (ctrl / "sgconfig.yml").write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n", encoding="utf-8"
    )
    (ctrl / "rules").mkdir()
    (ctrl / "tests").mkdir()
    (ctrl / "rules" / "single.yml").write_text(
        "id: single\nlanguage: python\nrule:\n  pattern: 'alpha()'\n", encoding="utf-8"
    )
    (ctrl / "rules" / "empty.yml").write_text(
        "id: empty-rule\nlanguage: python\nrule:\n  pattern: ''\n", encoding="utf-8"
    )
    (ctrl / "tests" / "single.yml").write_text(
        "id: t-single\nruleId: single\nvalid: ['gamma()']\ninvalid: ['alpha()']\n",
        encoding="utf-8",
    )
    _BatchedFakeWrapper.search_many_calls = 0
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend", _BatchedFakeWrapper
    )
    assert ast_workflows.test_command(str(ctrl / "sgconfig.yml")) == 0
    _ = capsys.readouterr()
    assert _BatchedFakeWrapper.search_many_calls == 1

    (ctrl / "tests" / "empty.yml").write_text(
        "id: t-empty\nruleId: empty-rule\nvalid: ['gamma()']\n", encoding="utf-8"
    )
    assert ast_workflows.test_command(str(ctrl / "sgconfig.yml")) == 1
    assert "rule empty-rule has an empty pattern" in capsys.readouterr().err


def test_c4_f6_python_rejects_legacy_v3_timestamp_only_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from tensor_grep.cli import symbols_cache_auth

    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )
    _write_project(tmp_path, _RULE_WITH_SEVERITY)
    (tmp_path / ".tg_cache" / "ast").mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "sgconfig.yml"
    rule_path = tmp_path / "rules" / "r1.yml"
    _write_cache_payload(
        tmp_path,
        {
            "cache_schema_version": 3,
            "config_path": str(cfg.resolve()),
            "config_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(),
            "validation_metadata": {
                "rule_files": {str(rule_path): rule_path.stat().st_mtime_ns},
                "test_files": {},
                "tree_dirs": {},
            },
        },
        sign_key=_TEST_RUST_AST_MAC_KEY,
    )

    _pcfg, rule_specs, _files, _tests, _hints = ast_workflows._load_ast_project_data(str(cfg))
    assert rule_specs[0]["severity"] == "high"


def test_c4_f6_python_invalidates_v4_cache_on_older_or_same_mtime_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import os

    from tensor_grep.cli import symbols_cache_auth

    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )
    _write_project(tmp_path, _RULE_WITH_SEVERITY)
    (tmp_path / "tests").mkdir(exist_ok=True)
    test_path = tmp_path / "tests" / "t1.yml"
    orig_test_text = "id: t1\nruleId: r1\ninvalid: ['danger(1)']\n"
    test_path.write_text(orig_test_text, encoding="utf-8")

    cfg = tmp_path / "sgconfig.yml"
    cfg.write_text(
        "ruleDirs:\n  - rules\ntestDirs:\n  - tests\nlanguage: python\n", encoding="utf-8"
    )
    (tmp_path / ".tg_cache" / "ast").mkdir(parents=True, exist_ok=True)
    rule_path = tmp_path / "rules" / "r1.yml"

    def _write_v4_cache() -> tuple[int, int]:
        r_stat = rule_path.stat()
        t_stat = test_path.stat()
        _write_cache_payload(
            tmp_path,
            {
                "cache_schema_version": 4,
                "config_path": str(cfg.resolve()),
                "config_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(),
                "validation_metadata": {
                    "rule_files": {str(rule_path): r_stat.st_mtime_ns},
                    "test_files": {str(test_path): t_stat.st_mtime_ns},
                    "tree_dirs": {str(tmp_path): tmp_path.stat().st_mtime_ns},
                    "rule_file_sha256": {
                        str(rule_path): hashlib.sha256(rule_path.read_bytes()).hexdigest()
                    },
                    "test_file_sha256": {
                        str(test_path): hashlib.sha256(test_path.read_bytes()).hexdigest()
                    },
                },
            },
            sign_key=_TEST_RUST_AST_MAC_KEY,
        )
        return r_stat.st_mtime_ns, t_stat.st_mtime_ns

    orig_rule_ns, orig_test_ns = _write_v4_cache()

    # Positive control: unchanged files hit v4 cache ("stale").
    _, hit_specs, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert hit_specs[0]["severity"] == "stale"

    # 1. Rule file modified with OLDER mtime -> must miss and reload ("high").
    rule_path.write_text(
        "id: r1\nlanguage: python\nseverity: high\nmessage: changed\npattern: danger(x)\n",
        encoding="utf-8",
    )
    os.utime(rule_path, ns=(orig_rule_ns - 60_000_000_000, orig_rule_ns - 60_000_000_000))
    _, miss_older_rule, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert miss_older_rule[0]["severity"] == "high"

    # 2. Rule file modified with EXACT SAME mtime -> must miss and reload ("high").
    os.utime(rule_path, ns=(orig_rule_ns, orig_rule_ns))
    _, miss_same_rule, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert miss_same_rule[0]["severity"] == "high"

    # Restore original rule content+mtime, re-seed v4 cache, then modify test file with OLDER/SAME mtime.
    rule_path.write_text(_RULE_WITH_SEVERITY, encoding="utf-8")
    os.utime(rule_path, ns=(orig_rule_ns, orig_rule_ns))
    _write_v4_cache()

    test_path.write_text("id: t1\nruleId: r1\ninvalid: ['other(1)']\n", encoding="utf-8")
    os.utime(test_path, ns=(orig_test_ns - 60_000_000_000, orig_test_ns - 60_000_000_000))
    _, miss_older_test, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert miss_older_test[0]["severity"] == "high"

    os.utime(test_path, ns=(orig_test_ns, orig_test_ns))
    _, miss_same_test, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert miss_same_test[0]["severity"] == "high"

    # Restore test file, re-seed v4 cache, and verify older tree_dir mtime also invalidates (!=).
    test_path.write_text(orig_test_text, encoding="utf-8")
    os.utime(test_path, ns=(orig_test_ns, orig_test_ns))
    _write_v4_cache()
    orig_root_ns = tmp_path.stat().st_mtime_ns
    os.utime(tmp_path, ns=(orig_root_ns - 60_000_000_000, orig_root_ns - 60_000_000_000))
    _, miss_older_dir, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert miss_older_dir[0]["severity"] == "high"
    os.utime(tmp_path, ns=(orig_root_ns, orig_root_ns))

    # Missing digest entry in rule_file_sha256 must fail closed and rebuild.
    r_stat = rule_path.stat()
    t_stat = test_path.stat()
    _write_cache_payload(
        tmp_path,
        {
            "cache_schema_version": 4,
            "config_path": str(cfg.resolve()),
            "config_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(),
            "validation_metadata": {
                "rule_files": {str(rule_path): r_stat.st_mtime_ns},
                "test_files": {str(test_path): t_stat.st_mtime_ns},
                "tree_dirs": {str(tmp_path): tmp_path.stat().st_mtime_ns},
                "rule_file_sha256": {},
                "test_file_sha256": {
                    str(test_path): hashlib.sha256(test_path.read_bytes()).hexdigest()
                },
            },
        },
        sign_key=_TEST_RUST_AST_MAC_KEY,
    )
    _, miss_missing_digest, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert miss_missing_digest[0]["severity"] == "high"


def test_c4_f6_python_invalidates_v4_cache_on_added_rule_with_restored_dir_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import os

    from tensor_grep.cli import ast_workflow_rules, symbols_cache_auth

    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )
    _write_project(tmp_path, _RULE_WITH_SEVERITY)
    (tmp_path / ".tg_cache" / "ast").mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "sgconfig.yml"
    rule_path = tmp_path / "rules" / "r1.yml"
    r_stat = rule_path.stat()
    _write_cache_payload(
        tmp_path,
        {
            "cache_schema_version": 4,
            "config_path": str(cfg.resolve()),
            "config_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(),
            "validation_metadata": {
                "rule_files": {str(rule_path): r_stat.st_mtime_ns},
                "test_files": {},
                "tree_dirs": {str(tmp_path): tmp_path.stat().st_mtime_ns},
                "rule_file_sha256": {
                    str(rule_path): hashlib.sha256(rule_path.read_bytes()).hexdigest()
                },
                "test_file_sha256": {},
            },
        },
        sign_key=_TEST_RUST_AST_MAC_KEY,
    )

    # Positive control: hits cache ("stale").
    _, hit_specs, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert hit_specs[0]["severity"] == "stale"

    # Add rules/r2.yml and restore rules/ directory mtime.
    rules_dir = tmp_path / "rules"
    orig_rules_ns = rules_dir.stat().st_mtime_ns
    (rules_dir / "r2.yml").write_text(
        "id: r2\nlanguage: python\nseverity: high\nmessage: new\npattern: beta(x)\n",
        encoding="utf-8",
    )
    os.utime(rules_dir, ns=(orig_rules_ns, orig_rules_ns))

    _, rebuilt_specs, _, _, _ = ast_workflow_rules._load_ast_project_data(str(cfg))
    by_id = {spec["id"]: spec for spec in rebuilt_specs}
    assert set(by_id) == {"r1", "r2"}
    assert by_id["r1"]["severity"] == "high"


def test_ast_project_cache_path_matches_rust_for_windows_extended_and_unc_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from tensor_grep.cli import ast_workflow_rules, symbols_cache_auth

    strip = ast_workflow_rules._strip_windows_extended_prefix
    assert strip(r"\\?\C:\repo\custom.yml") == r"C:\repo\custom.yml"
    assert strip(r"\\?\UNC\server\share\custom.yml") == r"\\server\share\custom.yml"
    assert strip(r"\\?\unc\server\share\custom.yml") == r"\\server\share\custom.yml"
    assert strip(r"\\server\share\custom.yml") == r"\\server\share\custom.yml"

    # Parity check on custom-config cache filename hashing.
    assert (
        hashlib.sha256(strip(r"\\?\C:\repo\custom.yml").encode("utf-8")).hexdigest()[:16]
        == hashlib.sha256(rb"C:\repo\custom.yml").hexdigest()[:16]
    )
    assert (
        hashlib.sha256(strip(r"\\?\UNC\server\share\custom.yml").encode("utf-8")).hexdigest()[:16]
        == hashlib.sha256(strip(r"\\?\unc\server\share\custom.yml").encode("utf-8")).hexdigest()[
            :16
        ]
        == hashlib.sha256(rb"\\server\share\custom.yml").hexdigest()[:16]
    )

    # Verify _load_ast_project_data strips \\?\ before hashing custom config path.
    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )
    _write_project(tmp_path, _RULE_WITH_SEVERITY)
    cfg = tmp_path / "custom.yml"
    cfg.write_text("ruleDirs:\n  - rules\nlanguage: python\n", encoding="utf-8")
    rule_path = tmp_path / "rules" / "r1.yml"
    clean_cfg = strip(str(cfg.resolve()))
    cfg_hash = hashlib.sha256(clean_cfg.encode("utf-8")).hexdigest()[:16]
    cache_dir = tmp_path / ".tg_cache" / "ast"
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload = _sign_project_cache_payload(
        {
            "cache_schema_version": 4,
            "config_path": clean_cfg,
            "config_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(),
            "project_cfg": {"ruleDirs": ["rules"], "testDirs": ["tests"], "language": "python"},
            "rule_specs": [
                {
                    "id": "r1",
                    "pattern": "danger(x)",
                    "language": "python",
                    "severity": "stale",
                    "message": "stale",
                }
            ],
            "candidate_files": [],
            "test_data": [],
            "orchestration_hints": {},
            "validation_metadata": {
                "rule_files": {str(rule_path): rule_path.stat().st_mtime_ns},
                "test_files": {},
                "tree_dirs": {},
                "rule_file_sha256": {
                    str(rule_path): hashlib.sha256(rule_path.read_bytes()).hexdigest()
                },
                "test_file_sha256": {},
            },
        },
        _TEST_RUST_AST_MAC_KEY,
    )
    (cache_dir / f"project_data_v6_{cfg_hash}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )

    real_resolve = Path.resolve

    def _extended_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "custom.yml":
            return Path(f"\\\\?\\{clean_cfg}")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _extended_resolve)
    _, hit_specs, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert hit_specs[0]["severity"] == "stale"


def test_c4_f6_python_yaml_inventory_preserves_case_distinct_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import os

    from tensor_grep.cli import ast_workflow_rules, symbols_cache_auth

    monkeypatch.setattr(
        symbols_cache_auth,
        "load_rust_domain_mac_key",
        lambda _checkout, _domain: _TEST_RUST_AST_MAC_KEY,
    )
    _write_project(tmp_path, _RULE_WITH_SEVERITY)
    (tmp_path / ".tg_cache" / "ast").mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "sgconfig.yml"
    rule_path = tmp_path / "rules" / "r1.yml"
    r_stat = rule_path.stat()
    _write_cache_payload(
        tmp_path,
        {
            "cache_schema_version": 4,
            "config_path": str(cfg.resolve()),
            "config_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(),
            "validation_metadata": {
                "rule_files": {str(rule_path): r_stat.st_mtime_ns},
                "test_files": {},
                "tree_dirs": {str(tmp_path): tmp_path.stat().st_mtime_ns},
                "rule_file_sha256": {
                    str(rule_path): hashlib.sha256(rule_path.read_bytes()).hexdigest()
                },
                "test_file_sha256": {},
            },
        },
        sign_key=_TEST_RUST_AST_MAC_KEY,
    )

    _, hit_specs, _, _, _ = ast_workflows._load_ast_project_data(str(cfg))
    assert hit_specs[0]["severity"] == "stale"

    norm_root = Path(ast_workflow_rules._strip_windows_extended_prefix(str(tmp_path.resolve())))
    rules_dir = norm_root / "rules"
    upper_rule = rules_dir / "R1.yml"
    if not upper_rule.exists():
        orig_rules_ns = rules_dir.stat().st_mtime_ns
        upper_rule.write_text(_RULE_WITH_SEVERITY, encoding="utf-8")
        os.utime(rules_dir, ns=(orig_rules_ns, orig_rules_ns))
    real_walk = os.walk

    def _case_sensitive_walk(top: object, *args: object, **kwargs: object) -> object:
        if Path(str(top)) == rules_dir:
            yield (str(rules_dir), [], ["r1.yml", "R1.yml"])
            return
        yield from real_walk(str(top), *args, **kwargs)

    monkeypatch.setattr(ast_workflow_rules.os, "walk", _case_sensitive_walk)
    enumerated = ast_workflow_rules._iter_yaml_files(norm_root, ["rules"])
    assert [p.name for p in enumerated] == ["R1.yml", "r1.yml"]
    _, rebuilt_specs, _, _, _ = ast_workflow_rules._load_ast_project_data(str(cfg))
    assert rebuilt_specs[0]["severity"] == "high"

    assert ast_workflow_rules._recorded_yaml_keys(
        {"rules/r1.yml": 1, "rules/R1.yml": 2}, norm_root
    ) == {"rules/r1.yml", "rules/R1.yml"}
    if os.name == "nt":
        mixed_upper = Path(str(norm_root).swapcase()) / "rules" / "R1.yml"
        assert ast_workflow_rules._relative_yaml_key(mixed_upper, norm_root) == "rules/R1.yml"
