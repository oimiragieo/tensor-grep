from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.ast_taint import (
    MAX_AST_DEPTH,
    analyze_source_taint,
    attach_taint_findings_to_scan_payload,
    scan_file_taint,
    scan_files_taint,
)
from tensor_grep.cli.main import app


def test_python_intraprocedural_and_1hop_taint_flows_exact_coords() -> None:
    source = "\n".join([
        "import os",  # 1
        "import subprocess",  # 2
        "from flask import request",  # 3
        "def build_cmd(arg):",  # 4
        "    return f'ls {arg}'",  # 5
        "def run_helper(cmd):",  # 6
        "    subprocess.run(cmd, shell=True)",  # 7
        "@app.route('/run')",  # 8
        "def handle_run(user_input):",  # 9
        "    raw = request.args.get('cmd')",  # 10
        "    cmd = f'echo {raw}'",  # 11
        "    subprocess.run(cmd, shell=True)",  # 12
        "    hop_cmd = build_cmd(user_input)",  # 13
        "    subprocess.run(hop_cmd, shell=True)",  # 14
        "    run_helper(raw)",  # 15
        "    expr = os.environ.get('EXPR')",  # 16
        "    eval(expr)",  # 17
        "    q = f\"SELECT * FROM users WHERE name = '{raw}'\"",  # 18
        "    cursor.execute(q)",  # 19
    ])
    flows = analyze_source_taint(source, language="python", file_path="app.py")
    observed = {(flow.source_line, flow.sink_line, flow.category) for flow in flows}
    expected = {
        (10, 12, "command_injection"),
        (9, 14, "command_injection"),
        (10, 7, "command_injection"),
        (16, 17, "code_execution"),
        (10, 19, "sql_injection"),
    }
    assert expected == observed, f"Expected exact flows {expected}, got {observed}"
    for flow in flows:
        assert flow.def_use_edges, f"Missing def_use_edges on {flow}"
        assert flow.path_nodes, f"Missing path_nodes on {flow}"


def test_javascript_and_typescript_taint_flows_exact() -> None:
    js_src = "\n".join([
        "const child_process = require('child_process');",  # 1
        "app.get('/exec', (req, res) => {",  # 2
        "  const cmd = req.query.cmd;",  # 3
        "  child_process.exec(cmd);",  # 4
        "  const html = '<b>' + req.params.name + '</b>';",  # 5
        "  el.innerHTML = html;",  # 6
        "  const sql = `SELECT * FROM items WHERE id = ${req.body.id}`;",  # 7
        "  db.query(sql);",  # 8
        "});",  # 9
    ])
    js_flows = analyze_source_taint(js_src, language="javascript", file_path="app.js")
    assert {(f.source_line, f.sink_line, f.category) for f in js_flows} == {
        (3, 4, "command_injection"),
        (5, 6, "xss"),
        (7, 8, "sql_injection"),
    }

    ts_src = "\n".join([
        "function handleRequest(req: any, el: HTMLElement) {",  # 1
        "  const code: string = req.body.code;",  # 2
        "  eval(code);",  # 3
        "  const markup: string = `<span>${req.query.msg}</span>`;",  # 4
        "  el.innerHTML = markup;",  # 5
        "}",  # 6
    ])
    ts_flows = analyze_source_taint(ts_src, language="typescript", file_path="app.ts")
    assert {(f.source_line, f.sink_line, f.category) for f in ts_flows} == {
        (2, 3, "code_execution"),
        (4, 5, "xss"),
    }


def test_rust_taint_flows_exact() -> None:
    rust_src = "\n".join([
        "use std::process::Command;",  # 1
        "fn main() {",  # 2
        "    let arg = std::env::args().nth(1).unwrap();",  # 3
        '    let cmd = format!("ls {}", arg);',  # 4
        '    Command::new("sh").arg("-c").arg(cmd);',  # 5
        '    let script = std::env::var("SCRIPT").unwrap();',  # 6
        "    engine.eval(script);",  # 7
        "}",  # 8
    ])
    flows = analyze_source_taint(rust_src, language="rust", file_path="main.rs")
    assert {(f.source_line, f.sink_line, f.category) for f in flows} == {
        (3, 5, "command_injection"),
        (6, 7, "code_execution"),
    }


def test_category_specific_and_unknown_sanitizers() -> None:
    # Unknown prefix-like functions must NOT sanitize anything
    unknown_src = "\n".join([
        "import subprocess",
        "from flask import request",
        "def run():",
        "    raw = request.args.get('cmd')",
        "    cleaned = validateCommand(raw)",
        "    subprocess.run(cleaned, shell=True)",
        "    cleaned2 = sanitize_custom(raw)",
        "    os.system(cleaned2)",
    ])
    unknown_flows = analyze_source_taint(unknown_src, language="python", file_path="u.py")
    assert {(f.sink_line, f.category) for f in unknown_flows} == {
        (6, "command_injection"),
        (8, "command_injection"),
    }

    # html.escape sanitizes XSS, NOT command_injection or sql_injection
    py_cross = "\n".join([
        "import html, shlex, subprocess",
        "from flask import request",
        "def run():",
        "    raw = request.args.get('q')",
        "    escaped = html.escape(raw)",
        "    subprocess.run(escaped, shell=True)",
        "    cursor.execute(escaped)",
        "    quoted = shlex.quote(raw)",
        "    subprocess.run(quoted, shell=True)",
        "    cursor.execute(quoted)",
    ])
    cross_flows = analyze_source_taint(py_cross, language="python", file_path="c.py")
    assert {(f.sink_line, f.category) for f in cross_flows} == {
        (6, "command_injection"),
        (7, "sql_injection"),
        (10, "sql_injection"),
    }


def test_mixed_origin_expressions_and_1hop_category_sanitizers() -> None:
    py_mixed = "\n".join([
        "import html, shlex, subprocess",  # 1
        "from flask import request",  # 2
        "def prep_html(x):",  # 3
        "    return html.escape(x)",  # 4
        "def mix_pair(a, b):",  # 5
        "    return html.escape(a) + shlex.quote(b)",  # 6
        "def run():",  # 7
        "    raw1 = request.args.get('a')",  # 8
        "    raw2 = request.args.get('b')",  # 9
        "    h = prep_html(raw1)",  # 10
        "    subprocess.run(h, shell=True)",  # 11 -> NOT sanitized for cmd
        "    m = mix_pair(raw1, raw2)",  # 12
        "    subprocess.run(m, shell=True)",  # 13 -> raw1 path not sanitized for cmd
    ])
    py_flows = analyze_source_taint(py_mixed, language="python", file_path="m.py")
    assert {(f.sink_line, f.category) for f in py_flows} == {
        (11, "command_injection"),
        (13, "command_injection"),
    }

    js_mixed = "\n".join([
        "function prepHtml(x) { return escapeHtml(x); }",  # 1
        "app.get('/m', (req, res) => {",  # 2
        "  const safePart = prepHtml(req.query.a);",  # 3
        "  el.innerHTML = safePart;",  # 4 -> safe for XSS
        "  const cmdPart = shellEscape(req.query.b);",  # 5
        "  const combined = safePart + cmdPart;",  # 6
        "  el.innerHTML = combined;",  # 7 -> cmdPart is NOT sanitized for XSS!
        "  child_process.exec(safePart);",  # 8 -> safePart is NOT sanitized for cmd!
        "});",  # 9
    ])
    js_flows = analyze_source_taint(js_mixed, language="javascript", file_path="m.js")
    assert {(f.sink_line, f.category) for f in js_flows} == {
        (7, "xss"),
        (8, "command_injection"),
    }


def test_keyword_args_multi_arg_sinks_exec_augmented_branch_and_string_literals() -> None:
    py_src = "\n".join([
        "import os, yaml",  # 1
        "from flask import request",  # 2
        "def run_helper(cmd):",  # 3
        "    os.system(cmd)",  # 4
        "def f(cond):",  # 5
        "    t = request.args.get('x')",  # 6
        "    run_helper(cmd=t)",  # 7 -> keyword arg helper
        "    yaml.load(stream=t)",  # 8 -> keyword arg sink
        "    cursor.execute(sql=t)",  # 9 -> keyword arg sql sink
        "    aug = request.args.get('y')",  # 10
        "    aug += ' --flag'",  # 11 -> augmented preserves taint
        "    os.system(aug)",  # 12
        "    branch_v = request.args.get('z')",  # 13
        "    if cond:",  # 14
        "        branch_v = 'safe'",  # 15 -> no else: must NOT kill taint
        "    os.system(branch_v)",  # 16
        "    both_safe = request.args.get('w')",  # 17
        "    if cond:",  # 18
        "        both_safe = 'a'",  # 19
        "    else:",  # 20
        "        both_safe = 'b'",  # 21
        "    os.system(both_safe)",  # 22 -> both branches safe -> clean
        "    lit = 'request.args.get(cmd)'",  # 23 -> string literal is NOT a source
        "    os.system(lit)",  # 24
    ])
    py_flows = analyze_source_taint(py_src, language="python", file_path="k.py")
    assert {(f.sink_line, f.category) for f in py_flows} == {
        (4, "command_injection"),
        (8, "deserialization"),
        (9, "sql_injection"),
        (12, "command_injection"),
        (16, "command_injection"),
    }

    js_src = "\n".join([
        "const child_process = require('child_process');",  # 1
        "app.get('/js', (req, res) => {",  # 2
        "  const body = req.query.body;",  # 3
        "  child_process.exec(body, []);",  # 4 -> exec with [] still uses shell!
        "  new Function('safeArg', body);",  # 5 -> multi-arg sink
        "  document.write('<b>', body);",  # 6 -> multi-arg sink
        "  let msg = req.query.m;",  # 7
        "  msg += ' suffix';",  # 8 -> augmented preserves taint
        "  el.innerHTML = msg;",  # 9
        "  const literal = 'req.query.fake';",  # 10 -> string literal is NOT a source
        "  eval(literal);",  # 11
        "});",  # 12
    ])
    js_flows = analyze_source_taint(js_src, language="javascript", file_path="k.js")
    assert {(f.sink_line, f.category) for f in js_flows} == {
        (4, "command_injection"),
        (5, "code_execution"),
        (6, "xss"),
        (9, "xss"),
    }


def test_sanitizers_and_safe_controls_produce_zero_false_positives() -> None:
    py_safe = """
import html
import shlex
import subprocess
from flask import request

@app.route("/safe")
def handle_safe():
    user_input = request.args.get("cmd")
    quoted = shlex.quote(user_input)
    subprocess.run(f"echo {quoted}", shell=True)

    reassigned = user_input
    reassigned = shlex.quote(reassigned)
    subprocess.run(reassigned, shell=True)

    subprocess.run(["echo", user_input], shell=False)
    subprocess.run(user_input)

    cursor.execute("SELECT * FROM users WHERE id = %s", (user_input,))
    safe_id = int(user_input)
    eval(safe_id)
"""
    assert analyze_source_taint(py_safe, language="python", file_path="safe.py") == []

    js_safe = """
app.get("/safe", (req, res) => {
  const safeHtml = escapeHtml(req.query.name);
  el.innerHTML = safeHtml;
  const cleanHtml = DOMPurify.sanitize(req.body.bio);
  el.innerHTML = `<div>${cleanHtml}</div>`;
  el.textContent = req.query.raw;
  db.query("SELECT * FROM users WHERE id = $1", [req.params.id]);
  child_process.execFile("ls", [req.query.dir]);
  child_process.spawn("ls", [req.query.dir], { shell: false, detached: true });
});
"""
    assert analyze_source_taint(js_safe, language="javascript", file_path="safe.js") == []

    rust_safe = """
fn run_safe() {
    let arg = std::env::args().nth(1).unwrap();
    Command::new("ls").arg(arg);
    sqlx::query("SELECT * FROM users WHERE id = $1").bind(arg);
}
"""
    assert analyze_source_taint(rust_safe, language="rust", file_path="safe.rs") == []


def test_taint_enforces_byte_node_confinement_and_parent_junction_refusal(tmp_path: Path) -> None:
    inside = tmp_path / "app.py"
    inside.write_text("import os\nx = input()\nos.system(x)\n", encoding="utf-8")

    outside = tmp_path.parent / "outside_secret.py"
    if outside != inside:
        outside.write_text("import os\nos.system(input())\n", encoding="utf-8")
        with pytest.raises(ValueError, match="outside root_dir"):
            scan_file_taint(outside, root_dir=tmp_path)

    with pytest.raises(ValueError, match="file_too_large"):
        scan_file_taint(inside, root_dir=tmp_path, max_bytes=8)

    with pytest.raises(ValueError, match="node_limit_exceeded"):
        scan_file_taint(inside, root_dir=tmp_path, max_nodes=3)

    # Parent symlink / Windows junction inside root_dir pointing to real subdir must be refused
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    real_file = real_dir / "inner.py"
    real_file.write_text("import os\nos.system(input())\n", encoding="utf-8")

    parent_link = tmp_path / "link_dir"
    created_parent_link = False
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(parent_link), str(real_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        created_parent_link = proc.returncode == 0
    else:
        try:
            os.symlink(real_dir, parent_link)
            created_parent_link = True
        except OSError:
            created_parent_link = False

    if created_parent_link:
        try:
            with pytest.raises(ValueError, match=r"symlink|reparse"):
                scan_file_taint(parent_link / "inner.py", root_dir=tmp_path)
            batch = scan_files_taint([real_file, parent_link / "inner.py"], root_dir=tmp_path)
            assert batch.files_scanned == 1
            assert batch.incomplete is True
            assert len(batch.skipped_files) == 1
        finally:
            if sys.platform == "win32":
                subprocess.run(["cmd", "/c", "rmdir", str(parent_link)], check=False)
            else:
                parent_link.unlink(missing_ok=True)


def test_taint_deep_nesting_deadline_budget_and_missing_parser_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Deep nesting > MAX_AST_DEPTH must never raise RecursionError
    depth = MAX_AST_DEPTH + 40
    nested_ifs = (
        "\n".join(("    " * i) + "if cond:" for i in range(depth))
        + "\n"
        + ("    " * depth)
        + "x = 1\n"
    )
    with pytest.raises(ValueError, match="depth_exceeded"):
        analyze_source_taint(nested_ifs, language="python", file_path="deep_if.py")

    deep_expr = "x = " + ("(" * (depth + 20)) + "1" + (")" * (depth + 20)) + "\n"
    with pytest.raises(ValueError, match="depth_exceeded"):
        analyze_source_taint(deep_expr, language="python", file_path="deep_expr.py")

    # 2. Expired deadline marks incomplete=True and partial=True on scan payload
    target = tmp_path / "vuln.py"
    target.write_text("import os\nos.system(input())\n", encoding="utf-8")
    expired_res = scan_files_taint(
        [target], root_dir=tmp_path, deadline_monotonic=time.monotonic() - 1.0
    )
    assert expired_res.incomplete is True
    assert expired_res.timed_out is True
    assert expired_res.partial_reason == "deadline"

    payload: dict[str, Any] = {"findings": [], "total_matches": 0}
    attach_taint_findings_to_scan_payload(
        payload,
        candidate_files=[str(target)],
        root_dir=tmp_path,
        ruleset_name="subprocess-safe",
        languages={"python"},
        deadline_monotonic=time.monotonic() - 1.0,
    )
    assert payload["partial"] is True
    assert payload["partial_reason"] == "deadline"
    assert payload["taint_incomplete"] is True

    # 3. Missing tree-sitter parser dependency fails gracefully without crashing batch
    def _missing_parser(_lang: str, is_tsx: bool = False) -> Any:
        raise ImportError("missing tree_sitter_python")

    monkeypatch.setattr("tensor_grep.cli.ast_taint._get_ts_parser", _missing_parser)
    missing_res = scan_files_taint([target], root_dir=tmp_path)
    assert missing_res.incomplete is True
    assert missing_res.partial_reason == "missing_parser"
    assert len(missing_res.skipped_files) == 1


def test_project_fast_path_without_candidate_discovery_still_runs_taint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tensor_grep.cli.ast_workflows as workflows
    from tensor_grep.cli.main import _run_ast_scan_payload
    from tensor_grep.core.result import SearchResult

    vuln = tmp_path / "app.py"
    vuln.write_text("import os\nos.system(input())\n", encoding="utf-8")

    class _FakeProjectWrapper:
        def is_available(self) -> bool:
            return True

        def search_project(self, _root: str, _config: str) -> dict[str, SearchResult]:
            return {}

    _FakeProjectWrapper.__name__ = "AstGrepWrapperBackend"
    monkeypatch.setattr(
        workflows, "_select_ast_backend_for_rule", lambda *_args: _FakeProjectWrapper()
    )
    payload = _run_ast_scan_payload(
        {"config_path": "fixture.yml", "root_dir": tmp_path, "language": "python"},
        [{"id": "dummy", "language": "python", "pattern": "print($X)"}],
        routing_reason="project-scan",
        project_scan_fast_path=True,
    )
    assert payload["taint_matches"] == 1
    assert payload["taint_findings"][0]["category"] == "command_injection"  # type: ignore[index]


def test_tg_scan_ruleset_attaches_taint_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "handler.py"
    target.write_text(
        "import subprocess\n"
        "from flask import request\n"
        "def run_req():\n"
        "    user_input = request.args.get('cmd')\n"
        "    cmd = f'echo {user_input}'\n"
        "    subprocess.run(cmd, shell=True)\n",
        encoding="utf-8",
    )

    res = CliRunner().invoke(
        app,
        ["scan", "--ruleset", "subprocess-safe", "--language", "python", "--path", ".", "--json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["taint_matches"] >= 1
    assert any(f["category"] == "command_injection" for f in payload["taint_findings"])


def test_tail_wildcard_sanitizers_do_not_sanitize_and_explicit_sanitizers_do() -> None:
    js_src = "\n".join([
        "app.get('/t', (req, res) => {",  # 1
        "  const raw = req.query.x;",  # 2
        "  el.innerHTML = unsafe.sanitizeHtml(raw);",  # 3 -> MUST NOT sanitize
        "  child_process.exec(attacker.shellEscape(raw));",  # 4 -> MUST NOT sanitize
        "  el.innerHTML = this.escapeHtml(raw);",  # 5 -> MUST NOT sanitize
        "  el.innerHTML = DOMPurify.sanitize(raw);",  # 6 -> safe
        "  el.innerHTML = purify.sanitize(raw);",  # 7 -> safe
        "  el.innerHTML = escapeHtml(raw);",  # 8 -> safe
        "});",  # 9
    ])
    flows = analyze_source_taint(js_src, language="javascript", file_path="san.js")
    assert {(f.sink_line, f.category) for f in flows} == {
        (3, "xss"),
        (4, "command_injection"),
        (5, "xss"),
    }


def test_taint_root_none_parent_chain_refuses_ancestor_junction_or_symlink(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_root"
    sub_dir = real_dir / "nested"
    sub_dir.mkdir(parents=True)
    inner = sub_dir / "inner.py"
    inner.write_text("import os\nos.system(input())\n", encoding="utf-8")

    assert len(scan_file_taint(inner, root_dir=None)) == 1

    link_dir = tmp_path / "link_root"
    created = False
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        created = proc.returncode == 0
    else:
        try:
            os.symlink(real_dir, link_dir)
            created = True
        except OSError:
            created = False

    if created:
        try:
            with pytest.raises(ValueError, match=r"symlink|reparse"):
                scan_file_taint(link_dir / "nested" / "inner.py", root_dir=None)
        finally:
            if sys.platform == "win32":
                subprocess.run(["cmd", "/c", "rmdir", str(link_dir)], check=False)
            else:
                link_dir.unlink(missing_ok=True)


def test_taint_exact_budgets_depth_exceeded_and_deadline_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import ast_taint

    # 1. Deep AST (> MAX_AST_DEPTH) fails closed even if a top-level sink precedes it
    depth = MAX_AST_DEPTH + 10
    deep_with_top_sink = (
        "import os\nos.system(input())\n"
        + "\n".join(("    " * i) + "if cond:" for i in range(depth))
        + "\n"
        + ("    " * depth)
        + "x = 1\n"
    )
    deep_file = tmp_path / "deep.py"
    deep_file.write_text(deep_with_top_sink, encoding="utf-8")
    with pytest.raises(ValueError, match="depth_exceeded"):
        scan_file_taint(deep_file, root_dir=tmp_path)
    deep_batch = scan_files_taint([deep_file], root_dir=tmp_path)
    assert deep_batch.flows == ()
    assert deep_batch.incomplete is True
    assert deep_batch.partial_reason == "scan_limit"
    assert deep_batch.files_examined == 1
    assert deep_batch.total_bytes == deep_file.stat().st_size

    # 2. max_files bounds total files attempted (files_examined) even when every file fails
    bad_files = [tmp_path / f"missing_{i}.py" for i in range(4)]
    limited = scan_files_taint(bad_files, root_dir=tmp_path, max_files=2)
    assert limited.files_examined == 2
    assert limited.files_scanned == 0
    assert limited.incomplete is True
    assert limited.partial_reason == "unreadable_path"
    assert len(limited.skipped_files) == 3  # 2 failed attempts + 1 scan_limit break entry

    # 3. total_bytes accumulates even for missing_parser failures
    vuln_a = tmp_path / "vuln_a.py"
    vuln_a.write_text("import os\nos.system(input())\n", encoding="utf-8")
    vuln_b = tmp_path / "vuln_b.py"
    vuln_b.write_text("import os\nos.system(input())\nos.system(input())\n", encoding="utf-8")

    def _missing(_lang: str, is_tsx: bool = False) -> Any:
        raise ImportError("no parser")

    with monkeypatch.context() as mp:
        mp.setattr(ast_taint, "_get_ts_parser", _missing)
        missing_res = scan_files_taint([vuln_a, vuln_b], root_dir=tmp_path)
        assert missing_res.total_bytes == vuln_a.stat().st_size + vuln_b.stat().st_size
        assert missing_res.files_examined == 2

    # 4. total_nodes + file_nodes > max_total_nodes discards over-budget file findings
    single_res = scan_files_taint([vuln_a], root_dir=tmp_path)
    node_cap = single_res.total_nodes + 1
    capped_res = scan_files_taint([vuln_a, vuln_b], root_dir=tmp_path, max_total_nodes=node_cap)
    assert capped_res.files_scanned == 1
    assert capped_res.total_nodes <= node_cap
    assert len(capped_res.flows) == 1
    assert capped_res.incomplete is True
    assert capped_res.partial_reason == "scan_limit"

    # 5. deadline_monotonic checked BEFORE candidate_resolver and AFTER each candidate file
    resolver_calls = 0

    def _counting_resolver() -> list[str]:
        nonlocal resolver_calls
        resolver_calls += 1
        return [str(vuln_a)]

    payload_pre: dict[str, Any] = {"findings": [], "total_matches": 0}
    attach_taint_findings_to_scan_payload(
        payload_pre,
        candidate_files=None,
        root_dir=tmp_path,
        ruleset_name="subprocess-safe",
        languages={"python"},
        deadline_monotonic=time.monotonic() - 1.0,
        candidate_resolver=_counting_resolver,
    )
    assert resolver_calls == 0
    assert payload_pre["taint_incomplete"] is True
    assert payload_pre["partial"] is True
    assert payload_pre["partial_reason"] == "deadline"

    ticks = iter([100.0, 105.0])
    with monkeypatch.context() as mp:
        mp.setattr(ast_taint.time, "monotonic", lambda: next(ticks, 105.0))
        post_res = scan_files_taint([vuln_a], root_dir=tmp_path, deadline_monotonic=102.0)
        assert post_res.files_scanned == 1
        assert post_res.timed_out is True
        assert post_res.incomplete is True
        assert post_res.partial_reason == "deadline"


def test_fast_path_late_candidate_discovery_stamps_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tensor_grep.cli.ast_workflows as workflows
    from tensor_grep.cli.main import _run_ast_scan_payload
    from tensor_grep.core.result import SearchResult

    payload_meta: dict[str, Any] = {"findings": [], "total_matches": 0}
    attach_taint_findings_to_scan_payload(
        payload_meta,
        candidate_files=None,
        root_dir=tmp_path,
        ruleset_name="subprocess-safe",
        languages={"python"},
        candidate_resolver=lambda: ([], True, "scan_limit"),
    )
    assert payload_meta["partial"] is True
    assert payload_meta["partial_reason"] == "scan_limit"

    payload_empty_fp: dict[str, Any] = {"findings": [], "total_matches": 0}
    attach_taint_findings_to_scan_payload(
        payload_empty_fp,
        candidate_files=None,
        root_dir=tmp_path,
        ruleset_name="subprocess-safe",
        languages={"python"},
        candidate_resolver=lambda: [],
        fast_path_rules_present=True,
    )
    assert payload_empty_fp["partial"] is True
    assert payload_empty_fp["partial_reason"] == "incomplete_discovery"

    (tmp_path / "app.py").write_text("import os\nos.system(input())\n", encoding="utf-8")

    class _FakeProjectWrapper:
        def is_available(self) -> bool:
            return True

        def search_project(self, _root: str, _config: str) -> dict[str, SearchResult]:
            return {}

    _FakeProjectWrapper.__name__ = "AstGrepWrapperBackend"
    monkeypatch.setattr(
        workflows, "_select_ast_backend_for_rule", lambda *_args: _FakeProjectWrapper()
    )

    from tensor_grep.io.directory_scanner import DirectoryScanner

    def _truncated_walk(self: DirectoryScanner, _path: str) -> list[str]:
        self.scan_truncated = True
        self.scan_truncation_cause = "max_scan_entries"
        return [str(tmp_path / "app.py")]

    monkeypatch.setattr(DirectoryScanner, "walk", _truncated_walk)
    payload_scan = _run_ast_scan_payload(
        {"config_path": "fixture.yml", "root_dir": tmp_path, "language": "python"},
        [{"id": "dummy", "language": "python", "pattern": "print($X)"}],
        routing_reason="project-scan",
        project_scan_fast_path=True,
    )
    assert payload_scan["partial"] is True
    assert payload_scan["partial_reason"] == "incomplete_discovery"
    assert payload_scan["scan_truncated"] is True


def test_taint_refuses_symlink_or_junction_root_dir_and_aggregate_deadline_break(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    target = real_dir / "app.py"
    target.write_text("import os\nos.system(input())\n", encoding="utf-8")

    link_root = tmp_path / "link_root"
    if os.name == "nt":
        import subprocess

        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_root), str(real_dir)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not link_root.exists():
            pytest.skip("Windows junction creation unavailable")
    else:
        try:
            link_root.symlink_to(real_dir, target_is_directory=True)
        except OSError:
            pytest.skip("POSIX symlink creation unavailable")

    with pytest.raises(ValueError, match="Refusing symlink or reparse point root_dir"):
        scan_file_taint(link_root / "app.py", root_dir=link_root)

    # Aggregate byte/node budget break after an elapsed deadline must still stamp timed_out=True.
    f1 = real_dir / "f1.py"
    f2 = real_dir / "f2.py"
    f1.write_text("x = 1\n", encoding="utf-8")
    f2.write_text("y = 2\n" * 10, encoding="utf-8")

    # 1) One-file aggregate-node-budget verification (total_nodes is never double-counted).
    single = scan_files_taint([f1], root_dir=real_dir)
    assert single.files_scanned == 1
    assert single.total_nodes > 0
    exact_one_file = scan_files_taint([f1], root_dir=real_dir, max_total_nodes=single.total_nodes)
    assert exact_one_file.files_scanned == 1
    assert exact_one_file.incomplete is False
    assert exact_one_file.total_nodes == single.total_nodes

    from tensor_grep.cli import ast_taint

    now = [100.0]
    real_validate = ast_taint._validate_confined_file
    real_analyze = ast_taint._analyze_source_taint_internal

    def _validate_and_expire_on_second(
        file_path: str | Path,
        *,
        root_dir: Path | None = None,
        max_bytes: int = ast_taint.MAX_TAINT_FILE_BYTES,
    ) -> tuple[Path, bytes]:
        if Path(file_path).name == "f2.py":
            now[0] = 200.0
        return real_validate(file_path, root_dir=root_dir, max_bytes=max_bytes)

    def _analyze_and_expire_on_second(*args: Any, **kwargs: Any) -> Any:
        if Path(str(kwargs.get("file_path", ""))).name == "f2.py":
            now[0] = 200.0
        return real_analyze(*args, **kwargs)

    monkeypatch.setattr(ast_taint.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ast_taint, "_validate_confined_file", _validate_and_expire_on_second)
    res_bytes = scan_files_taint(
        [f1, f2],
        root_dir=real_dir,
        max_total_bytes=f1.stat().st_size + 5,
        deadline_monotonic=150.0,
    )
    assert res_bytes.incomplete is True
    assert res_bytes.timed_out is True
    assert res_bytes.partial_reason == "deadline"
    assert any(
        item["reason"] == "scan_limit: aggregate byte budget exceeded"
        for item in res_bytes.skipped_files
    )

    now[0] = 100.0
    monkeypatch.setattr(ast_taint, "_validate_confined_file", real_validate)
    monkeypatch.setattr(ast_taint, "_analyze_source_taint_internal", _analyze_and_expire_on_second)
    res_nodes = scan_files_taint(
        [f1, f2],
        root_dir=real_dir,
        max_total_nodes=single.total_nodes + 2,
        deadline_monotonic=150.0,
    )
    assert res_nodes.incomplete is True
    assert res_nodes.timed_out is True
    assert res_nodes.partial_reason == "deadline"
    assert any(
        item["reason"] == "scan_limit: aggregate AST node budget exceeded"
        for item in res_nodes.skipped_files
    )
