"""Cycle 3 Codex R6 regression tests for receiver-alias pre-overwrite and dotted-prefix copies."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    DidOpenTextDocumentParams,
    Position,
    RenameParams,
    TextDocumentEdit,
    TextDocumentIdentifier,
    TextDocumentItem,
    WorkspaceEdit,
)

from tensor_grep.cli import lsp_rename_spans
from tensor_grep.cli.lsp_server import TensorGrepLSPServer, did_open, rename


def _direct_plan(ws: Path, files: dict[str, str]) -> lsp_rename_spans.NativeRenamePlan | None:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    docs: dict[str, lsp_rename_spans.ConfinedDocument] = {}
    file_paths: list[str] = []
    for name, text in files.items():
        p = (ws / name).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        file_paths.append(str(p))
        docs[lsp_rename_spans.doc_key(p)] = lsp_rename_spans.ConfinedDocument(
            resolved_path=p, uri=p.as_uri(), text=text, raw_bytes=len(text.encode("utf-8"))
        )
    prov = (ws / "provider.py").resolve()
    return lsp_rename_spans.build_native_rename_plan(
        workspace_root=ws,
        current_repo_map={"path": str(ws), "files": file_paths, "tests": []},
        defs_payload={
            "symbol": "widget",
            "definitions": [{"name": "widget", "kind": "function", "file": str(prov), "line": 1}],
        },
        refs_payload={"symbol": "widget", "definitions": [], "references": []},
        symbol="widget",
        open_buffers=docs,
        new_name="renewed",
        request_doc_key=lsp_rename_spans.doc_key(prov),
        request_line=0,
        request_span=(4, 10),
    )


def _rename_raw(
    tmp_path: Path, files: dict[str, str], at: tuple[str, int, int], new_name: str
) -> WorkspaceEdit | None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    server = TensorGrepLSPServer("test", "v1")
    uris: dict[str, str] = {}
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        uri = path.resolve().as_uri()
        did_open(
            server,
            DidOpenTextDocumentParams(
                text_document=TextDocumentItem(uri=uri, language_id="python", version=1, text=text)
            ),
        )
        uris[name] = uri
    target_name, line, character = at
    return rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uris[target_name]),
            position=Position(line=line, character=character),
            new_name=new_name,
        ),
    )


def _apply_edits(edit: WorkspaceEdit, files: dict[str, str], tmp_path: Path) -> dict[str, str]:
    uri_to_name = {(tmp_path / name).resolve().as_uri(): name for name in files}
    results = dict(files)
    for change in edit.document_changes or []:
        assert isinstance(change, TextDocumentEdit)
        name = uri_to_name[change.text_document.uri]
        lines = results[name].split("\n")
        for current in sorted(
            change.edits, key=lambda e: (e.range.start.line, e.range.start.character), reverse=True
        ):
            s, e = current.range.start, current.range.end
            lines[s.line : e.line + 1] = [
                lines[s.line][: s.character] + current.new_text + lines[e.line][e.character :]
            ]
        results[name] = "\n".join(lines)
    return results


def _run_python_check(run_dir: Path, files: dict[str, str], code: str) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        target = run_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(run_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_c3_b3_r6_f1_copied_package_receiver_pre_overwrite_and_escape_fail_closed(
    tmp_path: Path,
) -> None:
    prov_src = "def widget(): return 1\n"
    child_def = "def widget(): return 2\n"
    child_lam = "widget = lambda: 2\n"
    pkg_init = "import provider as child\nimport provider as q\n"

    fail_cases = (
        (
            "direct_alias_pre_ow",
            "import pkg\nx = pkg\nvalue = x.child.widget()\nimport pkg.child\n",
        ),
        (
            "chained_ann_alias_pre_ow",
            "import pkg\nx: object = pkg\ny = x\nvalue = y.child.widget()\nimport pkg.child\n",
        ),
        (
            "leak_call_before_ow",
            "leak = lambda p: p\nimport pkg\nleak(pkg)\nimport pkg.child\nvalue = pkg.child.widget()\n",
        ),
        (
            "container_escape_before_ow",
            "import pkg\nitems = [pkg]\nimport pkg.child\n",
        ),
        (
            "local_fn_copy_before_ow",
            "import pkg\ndef f():\n    x = pkg\n    return x.child.widget()\nimport pkg.child\n",
        ),
    )
    for label, cons_src in fail_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": pkg_init,
            "pkg/child.py": child_def,
            "consumer.py": cons_src,
        }
        assert _direct_plan(tmp_path / f"{label}_plan", files) is None, label
        assert (
            _rename_raw(
                tmp_path / f"{label}_lsp",
                {**files, "pkg/child.py": child_lam},
                ("provider.py", 0, 4),
                "renewed",
            )
            is None
        ), label

    pos_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": f"{pkg_init}def other(): return 10\n",
        "pkg/child.py": child_def,
        "consumer.py": (
            "import pkg\n"
            "x = pkg\n"
            "import pkg.child\n"
            "other_fn = pkg.other\n"
            "val_real = x.child.widget()\n"
            "val_alias = x.q.widget() + other_fn()\n"
        ),
    }
    plan = _direct_plan(tmp_path / "pos_plan", pos_files)
    assert plan is not None
    cons_key = lsp_rename_spans.doc_key((tmp_path / "pos_plan" / "consumer.py").resolve())
    assert set(plan.spans_by_file[cons_key]) == {5}
    lsp_pos = {**pos_files, "pkg/child.py": child_lam}
    edit = _rename_raw(tmp_path / "pos_lsp", lsp_pos, ("provider.py", 0, 4), "renewed")
    assert edit is not None
    applied = _apply_edits(edit, lsp_pos, tmp_path / "pos_lsp")
    assert (
        applied["consumer.py"]
        == "import pkg\nx = pkg\nimport pkg.child\nother_fn = pkg.other\nval_real = x.child.widget()\nval_alias = x.q.renewed() + other_fn()\n"
    )
    _run_python_check(
        tmp_path / "pos_exec",
        applied,
        "import consumer; assert consumer.val_real == 2 and consumer.val_alias == 11",
    )


def test_c3_b3_r6_f2_copied_package_receiver_remaps_dotted_paths_and_refuses_escape(
    tmp_path: Path,
) -> None:
    prov_src = "def widget(): return 1\n"
    pkg_init = "import provider as q\ndef other(): return 10\n"
    pos_cons = (
        "import pkg\n"
        "x = pkg\n"
        "y = x\n"
        "a = b = pkg\n"
        "z: object = pkg\n"
        "r = y.q\n"
        "val = x.q.widget() + y.q.widget() + a.q.widget() + b.q.widget() + z.q.widget() + r.widget() + x.other()\n"
    )
    pos_files = {"provider.py": prov_src, "pkg/__init__.py": pkg_init, "consumer.py": pos_cons}
    plan = _direct_plan(tmp_path / "f2_pos_plan", pos_files)
    assert plan is not None
    cons_key = lsp_rename_spans.doc_key((tmp_path / "f2_pos_plan" / "consumer.py").resolve())
    assert len(plan.spans_by_file[cons_key][6]) == 6
    edit = _rename_raw(tmp_path / "f2_pos_lsp", pos_files, ("provider.py", 0, 4), "renewed")
    assert edit is not None
    applied = _apply_edits(edit, pos_files, tmp_path / "f2_pos_lsp")
    assert applied["consumer.py"] == pos_cons.replace(".widget()", ".renewed()")
    _run_python_check(
        tmp_path / "f2_pos_exec", applied, "import consumer; assert consumer.val == 16"
    )

    escape_cases = (
        ("leak_call", "leak = lambda p: p\nimport pkg\nleak(pkg)\n"),
        ("container_escape", "import pkg\nitems = [pkg]\n"),
        ("fn_local_copy", "import pkg\ndef f():\n    x = pkg\n    return x.q.widget()\n"),
        ("reassigned_copy", "import pkg\nx = pkg\nx = object()\n"),
    )
    for label, cons_src in escape_cases:
        files = {"provider.py": prov_src, "pkg/__init__.py": pkg_init, "consumer.py": cons_src}
        assert _direct_plan(tmp_path / f"esc_{label}_plan", files) is None, label
        assert (
            _rename_raw(tmp_path / f"esc_{label}_lsp", files, ("provider.py", 0, 4), "renewed")
            is None
        ), label

    reexport_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": pkg_init,
        "aliaser2.py": "import pkg\nx = pkg\n",
        "consumer.py": "from aliaser2 import x\nval = x.q.widget()\n",
    }
    re_plan = _direct_plan(tmp_path / "reexport_plan", reexport_files)
    assert re_plan is not None
    re_cons_key = lsp_rename_spans.doc_key((tmp_path / "reexport_plan" / "consumer.py").resolve())
    assert re_cons_key in re_plan.spans_by_file
    re_edit = _rename_raw(
        tmp_path / "reexport_lsp", reexport_files, ("provider.py", 0, 4), "renewed"
    )
    assert re_edit is not None
    re_applied = _apply_edits(re_edit, reexport_files, tmp_path / "reexport_lsp")
    assert re_applied["consumer.py"] == "from aliaser2 import x\nval = x.q.renewed()\n"
    _run_python_check(
        tmp_path / "reexport_exec", re_applied, "import consumer; assert consumer.val == 1"
    )

    cond_reexport = {
        "provider.py": prov_src,
        "pkg/__init__.py": pkg_init,
        "aliaser2.py": "import pkg\nflag = True\nif flag:\n    x = pkg\n",
        "consumer.py": "from aliaser2 import x\nval = x.q.widget()\n",
    }
    assert _direct_plan(tmp_path / "cond_re_plan", cond_reexport) is None
    assert (
        _rename_raw(tmp_path / "cond_re_lsp", cond_reexport, ("provider.py", 0, 4), "renewed")
        is None
    )

    deep_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": "",
        "pkg/sub/__init__.py": "import provider as q\n",
        "consumer.py": "import pkg.sub\ns = pkg.sub\nval = s.q.widget()\n",
    }
    deep_edit = _rename_raw(tmp_path / "deep_lsp", deep_files, ("provider.py", 0, 4), "renewed")
    assert deep_edit is not None
    deep_applied = _apply_edits(deep_edit, deep_files, tmp_path / "deep_lsp")
    assert deep_applied["consumer.py"] == "import pkg.sub\ns = pkg.sub\nval = s.q.renewed()\n"
    _run_python_check(
        tmp_path / "deep_exec", deep_applied, "import consumer; assert consumer.val == 1"
    )

    deep_escape = {
        **deep_files,
        "consumer.py": "leak = lambda p: p\nimport pkg.sub\nleak(pkg.sub)\n",
    }
    assert _direct_plan(tmp_path / "deep_esc_plan", deep_escape) is None
    assert (
        _rename_raw(tmp_path / "deep_esc_lsp", deep_escape, ("provider.py", 0, 4), "renewed")
        is None
    )


def test_c3_b3_r7_root_to_deep_receiver_alias_chain_and_escape_before_overwrite(
    tmp_path: Path,
) -> None:
    prov_src = "def widget(): return 1\n"
    pkg_init = "other = lambda: 99\n"
    sub_init = "import provider as q\nother = lambda: 77\n"
    q_def = "def widget(): return 2\n"
    q_lam = "widget = lambda: 2\n"

    fail_cases = (
        (
            "r7_repro",
            "import pkg.sub\nx = pkg\ny = x.sub\nvalue = y.q.widget()\nimport pkg.sub.q\n",
        ),
        (
            "escape_root_alias",
            "leak = lambda p: p\nimport pkg.sub\nx = pkg\nleak(x)\nimport pkg.sub.q\nvalue = pkg.sub.q.widget()\n",
        ),
        (
            "escape_sub_alias",
            "leak = lambda p: p\nimport pkg.sub\nx = pkg\nleak(x.sub)\nimport pkg.sub.q\n",
        ),
        (
            "from_import_pre_ow",
            "from pkg import sub\nvalue = sub.q.widget()\nimport pkg.sub.q\n",
        ),
    )
    for label, cons_src in fail_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": pkg_init,
            "pkg/sub/__init__.py": sub_init,
            "pkg/sub/q.py": q_def,
            "consumer.py": cons_src,
        }
        assert _direct_plan(tmp_path / f"{label}_plan", files) is None, label
        assert (
            _rename_raw(
                tmp_path / f"{label}_lsp",
                {**files, "pkg/sub/q.py": q_lam},
                ("provider.py", 0, 4),
                "renewed",
            )
            is None
        ), label

    from_post_cons = "from pkg import sub\nimport pkg.sub.q\nval_real = sub.q.widget()\n"
    from_post_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": pkg_init,
        "pkg/sub/__init__.py": sub_init,
        "pkg/sub/q.py": q_def,
        "consumer.py": from_post_cons,
    }
    from_post_plan = _direct_plan(tmp_path / "from_post_plan", from_post_files)
    assert from_post_plan is not None
    from_cons_key = lsp_rename_spans.doc_key(
        (tmp_path / "from_post_plan" / "consumer.py").resolve()
    )
    assert from_cons_key not in from_post_plan.spans_by_file
    from_post_lsp = {**from_post_files, "pkg/sub/q.py": q_lam}
    from_post_edit = _rename_raw(
        tmp_path / "from_post_lsp", from_post_lsp, ("provider.py", 0, 4), "renewed"
    )
    assert from_post_edit is not None
    from_post_applied = _apply_edits(from_post_edit, from_post_lsp, tmp_path / "from_post_lsp")
    assert from_post_applied["consumer.py"] == from_post_cons
    _run_python_check(
        tmp_path / "from_post_exec",
        from_post_applied,
        "import consumer; assert consumer.val_real == 2",
    )

    pos_cons = (
        "import pkg.sub\n"
        "x = pkg\n"
        "y = x.sub\n"
        "import pkg.sub.q\n"
        "sib = x.other() + y.other()\n"
        "val_real = y.q.widget()\n"
        "val_keep = y.keep.widget()\n"
    )
    pos_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": pkg_init,
        "pkg/sub/__init__.py": "import provider as q\nimport provider as keep\nother = lambda: 77\n",
        "pkg/sub/q.py": q_def,
        "consumer.py": pos_cons,
    }
    pos_plan = _direct_plan(tmp_path / "r7_pos_plan", pos_files)
    assert pos_plan is not None
    pos_cons_key = lsp_rename_spans.doc_key((tmp_path / "r7_pos_plan" / "consumer.py").resolve())
    assert set(pos_plan.spans_by_file[pos_cons_key]) == {6}
    pos_lsp = {**pos_files, "pkg/sub/q.py": q_lam}
    pos_edit = _rename_raw(tmp_path / "r7_pos_lsp", pos_lsp, ("provider.py", 0, 4), "renewed")
    assert pos_edit is not None
    pos_applied = _apply_edits(pos_edit, pos_lsp, tmp_path / "r7_pos_lsp")
    assert pos_applied["consumer.py"] == pos_cons.replace(
        "val_keep = y.keep.widget()", "val_keep = y.keep.renewed()"
    )
    _run_python_check(
        tmp_path / "r7_pos_exec",
        pos_applied,
        "import consumer; assert consumer.sib == 176 and consumer.val_real == 2 and consumer.val_keep == 1",
    )

    cond_sub_init = "flag = True\nif flag:\n    import provider as q\n"
    cond_pre_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": pkg_init,
        "pkg/sub/__init__.py": cond_sub_init,
        "pkg/sub/q.py": q_def,
        "consumer.py": "from pkg import sub\nvalue = sub.q.widget()\nimport pkg.sub.q\n",
    }
    assert _direct_plan(tmp_path / "cond_from_pre_plan", cond_pre_files) is None
    assert (
        _rename_raw(
            tmp_path / "cond_from_pre_lsp",
            {**cond_pre_files, "pkg/sub/q.py": q_lam},
            ("provider.py", 0, 4),
            "renewed",
        )
        is None
    )
    cond_post_files = {**cond_pre_files, "consumer.py": from_post_cons}
    assert _direct_plan(tmp_path / "cond_from_post_plan", cond_post_files) is not None
    cond_post_lsp = {**cond_post_files, "pkg/sub/q.py": q_lam}
    cond_post_edit = _rename_raw(
        tmp_path / "cond_from_post_lsp", cond_post_lsp, ("provider.py", 0, 4), "renewed"
    )
    assert cond_post_edit is not None
    assert (
        _apply_edits(cond_post_edit, cond_post_lsp, tmp_path / "cond_from_post_lsp")["consumer.py"]
        == from_post_cons
    )


def test_c3_b3_r8_sibling_call_before_overwrite_and_from_import_overwrite_conflict_fail_closed(
    tmp_path: Path,
) -> None:
    prov_src = "def widget(): return 1\n"
    pkg_init = "def other(): return sub\n"
    sub_init = "import provider as q\nimport provider as keep\nother = lambda: 77\n"
    q_def = "def widget(): return 2\n"
    q_lam = "widget = lambda: 2\n"

    fail_cases = (
        (
            "chained_sibling_call_pre_ow",
            "import pkg.sub\nx = pkg\nvalue = x.other().q.widget()\nimport pkg.sub.q\n",
        ),
        (
            "stored_sibling_call_pre_ow",
            "import pkg.sub\nx = pkg\ny = x.other()\nvalue = y.q.widget()\nimport pkg.sub.q\n",
        ),
        (
            "from_import_after_ow",
            "import pkg.sub.q\nfrom pkg.sub import q\nvalue = q.widget()\n",
        ),
        (
            "from_import_before_ow",
            "from pkg.sub import q\nimport pkg.sub.q\nvalue = q.widget()\n",
        ),
    )
    for label, cons_src in fail_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": pkg_init,
            "pkg/sub/__init__.py": sub_init,
            "pkg/sub/q.py": q_def,
            "consumer.py": cons_src,
        }
        assert _direct_plan(tmp_path / f"{label}_plan", files) is None, label
        assert (
            _rename_raw(
                tmp_path / f"{label}_lsp",
                {**files, "pkg/sub/q.py": q_lam},
                ("provider.py", 0, 4),
                "renewed",
            )
            is None
        ), label

    pos_cons = (
        "import pkg.sub\n"
        "x = pkg\n"
        "y = x.sub\n"
        "import pkg.sub.q\n"
        "sib = x.other() + y.other()\n"
        "val_real = y.q.widget()\n"
        "val_keep = y.keep.widget()\n"
    )
    pos_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": "other = lambda: 99\n",
        "pkg/sub/__init__.py": sub_init,
        "pkg/sub/q.py": q_def,
        "consumer.py": pos_cons,
    }
    pos_plan = _direct_plan(tmp_path / "r8_pos_plan", pos_files)
    assert pos_plan is not None
    pos_cons_key = lsp_rename_spans.doc_key((tmp_path / "r8_pos_plan" / "consumer.py").resolve())
    assert set(pos_plan.spans_by_file[pos_cons_key]) == {6}
    pos_lsp = {**pos_files, "pkg/sub/q.py": q_lam}
    pos_edit = _rename_raw(tmp_path / "r8_pos_lsp", pos_lsp, ("provider.py", 0, 4), "renewed")
    assert pos_edit is not None
    pos_applied = _apply_edits(pos_edit, pos_lsp, tmp_path / "r8_pos_lsp")
    assert pos_applied["consumer.py"] == pos_cons.replace(
        "val_keep = y.keep.widget()", "val_keep = y.keep.renewed()"
    )
    _run_python_check(
        tmp_path / "r8_pos_exec",
        pos_applied,
        "import consumer; assert consumer.sib == 176 and consumer.val_real == 2 and consumer.val_keep == 1",
    )


def test_c3_b3_r9_wildcard_import_overwrite_conflict_fails_closed(tmp_path: Path) -> None:
    prov_src = "def widget(): return 1\n"
    pkg_init = ""
    sub_init = "import provider as q\nimport provider as keep\n"
    q_def = "def widget(): return 2\n"
    q_lam = "widget = lambda: 2\n"

    fail_cases: tuple[tuple[str, dict[str, str]], ...] = (
        (
            "ow_before_star",
            {
                "consumer.py": "import pkg.sub.q\nfrom pkg.sub import *\nvalue = q.widget()\n",
            },
        ),
        (
            "star_before_ow",
            {
                "consumer.py": "from pkg.sub import *\nimport pkg.sub.q\nvalue = q.widget()\n",
            },
        ),
        (
            "star_before_cond_ow",
            {
                "consumer.py": (
                    "flag = True\nfrom pkg.sub import *\nif flag:\n    import pkg.sub.q\nvalue = q.widget()\n"
                ),
            },
        ),
        (
            "cond_ow_before_star",
            {
                "consumer.py": (
                    "flag = True\nif flag:\n    import pkg.sub.q\nfrom pkg.sub import *\nvalue = q.widget()\n"
                ),
            },
        ),
        (
            "transitive_star_reexport",
            {
                "mid.py": "import pkg.sub.q\nfrom pkg.sub import *\n",
                "consumer.py": "from mid import q\nvalue = q.widget()\n",
            },
        ),
    )
    for label, extra_files in fail_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": pkg_init,
            "pkg/sub/__init__.py": sub_init,
            "pkg/sub/q.py": q_def,
            **extra_files,
        }
        assert _direct_plan(tmp_path / f"{label}_plan", files) is None, label
        assert (
            _rename_raw(
                tmp_path / f"{label}_lsp",
                {**files, "pkg/sub/q.py": q_lam},
                ("provider.py", 0, 4),
                "renewed",
            )
            is None
        ), label

    target_mod_fail_cases = (
        (
            "target_mod_star_ow",
            "import pkg.sub.widget\nfrom pkg.sub import *\nvalue = widget()\n",
        ),
        (
            "target_mod_explicit_ow",
            "import pkg.sub.widget\nfrom pkg.sub import widget\nvalue = widget()\n",
        ),
    )
    for label, cons_src in target_mod_fail_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": pkg_init,
            "pkg/sub/__init__.py": "from provider import widget\n",
            "pkg/sub/widget.py": "x = 1\n",
            "consumer.py": cons_src,
        }
        assert _direct_plan(tmp_path / f"{label}_plan", files) is None, label
        assert (
            _rename_raw(
                tmp_path / f"{label}_lsp",
                files,
                ("provider.py", 0, 4),
                "renewed",
            )
            is None
        ), label

    pos_cons = "from pkg.sub import *\nvalue = keep.widget()\n"
    pos_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": pkg_init,
        "pkg/sub/__init__.py": sub_init,
        "pkg/sub/q.py": q_def,
        "consumer.py": pos_cons,
    }
    pos_plan = _direct_plan(tmp_path / "r9_pos_plan", pos_files)
    assert pos_plan is not None
    pos_cons_key = lsp_rename_spans.doc_key((tmp_path / "r9_pos_plan" / "consumer.py").resolve())
    assert set(pos_plan.spans_by_file[pos_cons_key]) == {1}
    pos_lsp = {**pos_files, "pkg/sub/q.py": q_lam}
    pos_edit = _rename_raw(tmp_path / "r9_pos_lsp", pos_lsp, ("provider.py", 0, 4), "renewed")
    assert pos_edit is not None
    pos_applied = _apply_edits(pos_edit, pos_lsp, tmp_path / "r9_pos_lsp")
    assert pos_applied["consumer.py"] == "from pkg.sub import *\nvalue = keep.renewed()\n"
    _run_python_check(
        tmp_path / "r9_pos_exec",
        pos_applied,
        "import consumer; assert consumer.value == 1",
    )


def test_c3_b3_r10_transitive_workspace_submodule_overwrite_fails_closed(
    tmp_path: Path,
) -> None:
    prov_src = "def widget(): return 1\n"
    pkg_init = ""
    sub_widget_def = "def widget(): return 2\n"
    sub_widget_lam = "widget = lambda: 2\n"

    reexport_fail_cases: tuple[tuple[str, dict[str, str]], ...] = (
        (
            "explicit_transitive_ow",
            {
                "pkg/sub/__init__.py": "from provider import widget\n",
                "pkg/sub/widget.py": sub_widget_def,
                "helper.py": "import pkg.sub.widget\n",
                "consumer.py": "import helper\nfrom pkg.sub import widget\nvalue = widget.widget()\n",
            },
        ),
        (
            "wildcard_transitive_ow",
            {
                "pkg/sub/__init__.py": "from provider import widget\n",
                "pkg/sub/widget.py": sub_widget_def,
                "helper.py": "import pkg.sub.widget\n",
                "consumer.py": "import helper\nfrom pkg.sub import *\nvalue = widget.widget()\n",
            },
        ),
        (
            "dotted_transitive_ow",
            {
                "pkg/sub/__init__.py": "from provider import widget\n",
                "pkg/sub/widget.py": sub_widget_def,
                "helper.py": "import pkg.sub.widget\n",
                "consumer.py": "import helper\nimport pkg.sub\nvalue = pkg.sub.widget.widget()\n",
            },
        ),
        (
            "exported_alias_transitive_ow",
            {
                "pkg/sub/__init__.py": "import provider as q\n",
                "pkg/sub/q.py": sub_widget_def,
                "helper.py": "import pkg.sub.q\n",
                "consumer.py": "import helper\nimport pkg.sub\nvalue = pkg.sub.q.widget()\n",
            },
        ),
        (
            "broken_helper_ow",
            {
                "pkg/sub/__init__.py": "from provider import widget\n",
                "pkg/sub/widget.py": sub_widget_def,
                "helper.py": "x = (\n",
                "consumer.py": "import helper\nfrom pkg.sub import widget\nvalue = widget.widget()\n",
            },
        ),
    )
    for label, extra_files in reexport_fail_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": pkg_init,
            **extra_files,
        }
        assert _direct_plan(tmp_path / f"r10_{label}_plan", files) is None, label
        lsp_files = dict(files)
        if "pkg/sub/widget.py" in lsp_files:
            lsp_files["pkg/sub/widget.py"] = sub_widget_lam
        if "pkg/sub/q.py" in lsp_files:
            lsp_files["pkg/sub/q.py"] = sub_widget_lam
        assert (
            _rename_raw(
                tmp_path / f"r10_{label}_lsp",
                lsp_files,
                ("provider.py", 0, 4),
                "renewed",
            )
            is None
        ), label

    pos_files = {
        "provider.py": prov_src,
        "pkg/__init__.py": pkg_init,
        "pkg/sub/__init__.py": "from provider import widget\n",
        "pkg/sub/other.py": "other_val = 2\n",
        "helper.py": "import pkg.sub.other\n",
        "consumer.py": "import helper\nfrom pkg.sub import widget\nvalue = widget()\n",
    }
    pos_plan = _direct_plan(tmp_path / "r10_pos_plan", pos_files)
    assert pos_plan is not None
    pos_cons_key = lsp_rename_spans.doc_key((tmp_path / "r10_pos_plan" / "consumer.py").resolve())
    assert set(pos_plan.spans_by_file[pos_cons_key]) == {1, 2}
    pos_edit = _rename_raw(tmp_path / "r10_pos_lsp", pos_files, ("provider.py", 0, 4), "renewed")
    assert pos_edit is not None
    pos_applied = _apply_edits(pos_edit, pos_files, tmp_path / "r10_pos_lsp")
    assert (
        pos_applied["consumer.py"]
        == "import helper\nfrom pkg.sub import renewed\nvalue = renewed()\n"
    )
    _run_python_check(
        tmp_path / "r10_pos_exec",
        pos_applied,
        "import consumer; assert consumer.value == 1",
    )
