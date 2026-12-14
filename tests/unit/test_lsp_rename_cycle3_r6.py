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
            "other_fn = pkg.other\n"
            "import pkg.child\n"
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
        == "import pkg\nx = pkg\nother_fn = pkg.other\nimport pkg.child\nval_real = x.child.widget()\nval_alias = x.q.renewed() + other_fn()\n"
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
