"""The native rename must edit the SYMBOL, not the line it sits on.

`_workspace_edit_for_symbol`'s native branch built every `TextEdit` from `_location_from_entry`, a
range helper written for navigation: columns `0 .. len(line.strip())` of the entry's line (and, for a
definition, `end_line` -- the last line of the whole body). Using that as a rename edit range, with
`new_text=new_name`, REPLACED THE ENTIRE STATEMENT with the new name:
`result = create_invoice(3)` became `issue_invoice`, and the `def` line was cut mid-identifier into
the next line. The existing rename test only asserted `new_text`, never a range, so it passed.

These tests APPLY the returned edits to the real source text (the only oracle that cannot be fooled
by a plausible-looking range) and check the resulting program text.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    DidOpenTextDocumentParams,
    Position,
    RenameParams,
    TextDocumentIdentifier,
    TextDocumentItem,
    WorkspaceEdit,
)

from tensor_grep.cli.lsp_server import TensorGrepLSPServer, did_open, rename


def _open(server: TensorGrepLSPServer, path: Path, language_id: str = "python") -> str:
    uri = path.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=uri,
                language_id=language_id,
                version=1,
                text=path.read_text(encoding="utf-8"),
            )
        ),
    )
    return uri


def _cp(line: str, utf16_col: int) -> int:
    """Codepoint index of a UTF-16 column (the default encoding the server negotiates)."""
    units = 0
    for index, char in enumerate(line):
        if units >= utf16_col:
            return index
        units += len(char.encode("utf-16-le")) // 2
    return len(line)


def _apply(edit: WorkspaceEdit, originals: dict[str, str]) -> dict[str, str]:
    """Apply a WorkspaceEdit's text edits to `originals` (uri -> text); columns are UTF-16 units."""
    results = dict(originals)
    for change in edit.document_changes or []:
        uri = change.text_document.uri  # type: ignore[union-attr]
        lines = results[uri].split("\n")
        edits: list[Any] = sorted(
            change.edits,  # type: ignore[union-attr]
            key=lambda e: (e.range.start.line, e.range.start.character),
            reverse=True,
        )
        for current in edits:
            start, end = current.range.start, current.range.end
            head = lines[start.line][: _cp(lines[start.line], start.character)]
            tail = lines[end.line][_cp(lines[end.line], end.character) :]
            lines[start.line : end.line + 1] = [head + current.new_text + tail]
        results[uri] = "\n".join(lines)
    return results


def _rename_raw(
    tmp_path: Path,
    files: dict[str, str],
    at: tuple[str, int, int],
    new: str,
    *,
    language_id: str = "python",
) -> WorkspaceEdit | None:
    if language_id == "javascript":
        (tmp_path / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
    else:
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname='demo'\nversion='0.1.0'\n", "utf-8"
        )
    paths = {name: tmp_path / name for name in files}
    for name, text in files.items():
        paths[name].parent.mkdir(parents=True, exist_ok=True)
        paths[name].write_text(text, encoding="utf-8")
    server = TensorGrepLSPServer("test", "v1")
    uris = {name: _open(server, path, language_id=language_id) for name, path in paths.items()}
    name, line, character = at
    return rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uris[name]),
            position=Position(line=line, character=character),
            new_name=new,
        ),
    )


def _rename(
    tmp_path: Path,
    files: dict[str, str],
    at: tuple[str, int, int],
    new: str,
    *,
    language_id: str = "python",
) -> dict[str, str]:
    edit = _rename_raw(tmp_path, files, at, new, language_id=language_id)
    assert edit is not None
    uris = {name: (tmp_path / name).resolve().as_uri() for name in files}
    applied = _apply(edit, {uris[n]: files[n] for n in files})
    return {n: applied[uris[n]] for n in files}


def _write_applied_and_run_python(tmp_path: Path, files: dict[str, str], code: str) -> None:
    for name, text in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"python execution failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )


SERVICE = "def create_invoice(total: int) -> int:\n    return total + 1\n"
CONSUMER = "from service import create_invoice\n\nresult = create_invoice(3)\n"


def test_native_rename_replaces_only_the_symbol_in_definition_and_reference(
    tmp_path: Path,
) -> None:
    out = _rename(
        tmp_path,
        {"service.py": SERVICE, "consumer.py": CONSUMER},
        ("consumer.py", 2, 10),
        "issue_invoice",
    )

    assert out["service.py"] == "def issue_invoice(total: int) -> int:\n    return total + 1\n"
    assert out["consumer.py"].startswith("from service import issue_invoice\n\n")
    assert "result = issue_invoice(3)" in out["consumer.py"]
    _write_applied_and_run_python(
        tmp_path,
        out,
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import consumer; assert consumer.result == 4"
        ),
    )


def test_native_rename_updates_aliased_python_import_and_preserves_local_alias(
    tmp_path: Path,
) -> None:
    consumer = "from service import create_invoice as make_inv\n\nresult = make_inv(3)\n"
    out = _rename(
        tmp_path,
        {"service.py": SERVICE, "consumer.py": consumer},
        ("service.py", 0, 6),
        "issue_invoice",
    )

    assert out["service.py"] == "def issue_invoice(total: int) -> int:\n    return total + 1\n"
    assert out["consumer.py"] == (
        "from service import issue_invoice as make_inv\n\nresult = make_inv(3)\n"
    )
    _write_applied_and_run_python(
        tmp_path,
        out,
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import consumer; assert consumer.result == 4"
        ),
    )


def test_native_rename_handles_parenthesized_and_relative_python_imports(
    tmp_path: Path,
) -> None:
    service = (
        "def helper() -> int:\n"
        "    return 0\n\n\n"
        "def create_invoice(total: int) -> int:\n"
        "    return total + 1\n"
    )
    consumer = (
        "from .service import (\n"
        "    helper,\n"
        "    create_invoice,  # create_invoice\n"
        ")\n"
        "result = create_invoice(3)\n"
    )
    out = _rename(
        tmp_path,
        {"pkg/__init__.py": "", "pkg/service.py": service, "pkg/consumer.py": consumer},
        ("pkg/service.py", 4, 6),
        "issue_invoice",
    )

    assert "def issue_invoice(total: int) -> int:" in out["pkg/service.py"]
    assert out["pkg/consumer.py"] == (
        "from .service import (\n"
        "    helper,\n"
        "    issue_invoice,  # create_invoice\n"
        ")\n"
        "result = issue_invoice(3)\n"
    )
    _write_applied_and_run_python(
        tmp_path,
        out,
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import pkg.consumer; assert pkg.consumer.result == 4"
        ),
    )


def test_native_rename_skips_provably_disjoint_module_import_and_calls(
    tmp_path: Path,
) -> None:
    other = "create_invoice = lambda x: x + 10\n"
    other_consumer = "from other import create_invoice\n\nval = create_invoice(3)\n"
    out = _rename(
        tmp_path,
        {
            "service.py": SERVICE,
            "consumer.py": CONSUMER,
            "other.py": other,
            "other_consumer.py": other_consumer,
        },
        ("service.py", 0, 6),
        "issue_invoice",
    )

    assert out["service.py"] == "def issue_invoice(total: int) -> int:\n    return total + 1\n"
    assert out["consumer.py"] == "from service import issue_invoice\n\nresult = issue_invoice(3)\n"
    assert out["other.py"] == other
    assert out["other_consumer.py"] == other_consumer
    _write_applied_and_run_python(
        tmp_path,
        out,
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import consumer, other_consumer; "
            "assert consumer.result == 4; "
            "assert other_consumer.val == 13"
        ),
    )


def test_native_rename_refuses_ambiguous_multi_definition_fail_closed(
    tmp_path: Path,
) -> None:
    edit = _rename_raw(
        tmp_path,
        {
            "service_a.py": SERVICE,
            "service_b.py": SERVICE,
            "consumer.py": "from service_a import create_invoice\n\nresult = create_invoice(3)\n",
        },
        ("service_a.py", 0, 6),
        "issue_invoice",
    )
    assert edit is None


def test_native_rename_refuses_unresolvable_relative_import_fail_closed(
    tmp_path: Path,
) -> None:
    edit = _rename_raw(
        tmp_path,
        {
            "service.py": SERVICE,
            "consumer.py": "from ..service import create_invoice\n\nresult = create_invoice(3)\n",
        },
        ("service.py", 0, 6),
        "issue_invoice",
    )
    assert edit is None


def test_native_rename_does_not_touch_a_longer_identifier_on_the_same_line(
    tmp_path: Path,
) -> None:
    # CONTROL for identifier boundaries: `create_invoice_total` is a different name.
    consumer = "from service import create_invoice\n\ncreate_invoice_total = create_invoice(3)\n"
    out = _rename(
        tmp_path,
        {"service.py": SERVICE, "consumer.py": consumer},
        ("consumer.py", 2, 25),
        "issue_invoice",
    )

    assert "create_invoice_total = issue_invoice(3)" in out["consumer.py"]
    assert "issue_invoice_total" not in out["consumer.py"]


def test_native_rename_with_non_ascii_text_before_the_symbol_keeps_the_line_intact(
    tmp_path: Path,
) -> None:
    # CONTROL for column encoding: a non-BMP character before the symbol shifts utf-16 columns.
    consumer = (
        "from service import create_invoice\n\nlabel = '\U0001f600'; result = create_invoice(3)\n"
    )
    out = _rename(
        tmp_path,
        {"service.py": SERVICE, "consumer.py": consumer},
        ("consumer.py", 2, 25),
        "issue_invoice",
    )

    assert "label = '\U0001f600'; result = issue_invoice(3)" in out["consumer.py"]


def test_native_rename_preserves_string_literals_and_comments_on_definition_and_call_lines(
    tmp_path: Path,
) -> None:
    src = (
        'def issue(label="issue"):  # issue\n'
        '    text = "issue"\n'
        '    return issue("issue") + issue(label)  # issue\n'
    )
    out = _rename(
        tmp_path,
        {"app.py": src},
        ("app.py", 0, 4),
        "create",
    )

    assert (
        out["app.py"] == 'def create(label="issue"):  # issue\n'
        '    text = "issue"\n'
        '    return create("issue") + create(label)  # issue\n'
    )


def test_native_rename_preserves_non_ascii_prefix_and_strings_together(
    tmp_path: Path,
) -> None:
    src = (
        "def issue(x):\n"
        "    return x\n"
        'tag = "\U0001f600"; msg = "issue"; out = issue("issue") + issue(tag)  # issue\n'
    )
    out = _rename(
        tmp_path,
        {"app.py": src},
        ("app.py", 0, 4),
        "create",
    )

    assert (
        out["app.py"] == "def create(x):\n"
        "    return x\n"
        'tag = "\U0001f600"; msg = "issue"; out = create("issue") + create(tag)  # issue\n'
    )


def test_native_rename_refuses_syntax_error_file_fail_closed(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    service = tmp_path / "service.py"
    broken = tmp_path / "broken.py"
    service.write_text("def issue(x):\n    return x\n", encoding="utf-8")
    broken.write_text("def broken():\n    return issue(1)\n", encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    service_uri = _open(server, service)
    broken_uri = broken.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=broken_uri,
                language_id="python",
                version=1,
                text="def broken(:\n    return issue(1)\n",
            )
        ),
    )

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=service_uri),
            position=Position(line=0, character=4),
            new_name="create",
        ),
    )
    assert edit is None


def test_native_rename_refuses_unparsed_language_fail_closed() -> None:
    from tensor_grep.cli.lsp_rename_spans import extract_verified_file_symbol_spans

    assert (
        extract_verified_file_symbol_spans(
            "issue something\n",
            "notes.txt",
            "issue",
            [{"line": 1, "text": "issue something"}],
        )
        is None
    )


def test_native_rename_javascript_preserves_strings_and_comments(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_javascript")
    src = 'function issue(x = "issue") { // issue\n  return issue("issue");\n}\n'
    out = _rename(
        tmp_path,
        {"app.js": src},
        ("app.js", 0, 9),
        "create",
        language_id="javascript",
    )

    assert out["app.js"] == (
        'function create(x = "issue") { // issue\n  return create("issue");\n}\n'
    )


def test_native_rename_honors_noncanonical_uppercase_open_buffer_uri(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    service_path = tmp_path / "service.py"
    consumer_path = tmp_path / "consumer.py"
    service_path.write_text(SERVICE, encoding="utf-8")
    # Disk content has imports/calls on lines 0 and 2, while unsaved buffer shifts them down.
    consumer_path.write_text(CONSUMER, encoding="utf-8")
    unsaved_consumer = "\n\nfrom service import create_invoice\n\nresult = create_invoice(3)\n"

    server = TensorGrepLSPServer("test", "v1")
    service_uri = _open(server, service_path)
    canonical_consumer_uri = consumer_path.resolve().as_uri()
    assert canonical_consumer_uri.startswith("file://")
    uppercase_consumer_uri = "FILE://" + canonical_consumer_uri[len("file://") :]
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=uppercase_consumer_uri,
                language_id="python",
                version=1,
                text=unsaved_consumer,
            )
        ),
    )

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=service_uri),
            position=Position(line=0, character=6),
            new_name="issue_invoice",
        ),
    )
    assert edit is not None
    change_uris = [change.text_document.uri for change in (edit.document_changes or [])]
    assert uppercase_consumer_uri in change_uris
    assert canonical_consumer_uri not in change_uris

    applied = _apply(
        edit,
        {
            service_uri: SERVICE,
            uppercase_consumer_uri: unsaved_consumer,
        },
    )
    assert applied[uppercase_consumer_uri] == (
        "\n\nfrom service import issue_invoice\n\nresult = issue_invoice(3)\n"
    )
    _write_applied_and_run_python(
        tmp_path,
        {
            "service.py": applied[service_uri],
            "consumer.py": applied[uppercase_consumer_uri],
        },
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import consumer; assert consumer.result == 4"
        ),
    )


def test_native_rename_handles_import_mod_as_alias_and_disjoint_wildcard(
    tmp_path: Path,
) -> None:
    other = "value = lambda x: x + 10\n"
    mixed = (
        "from other import value as create_invoice\n"
        "import service as svc\n"
        "x = create_invoice(1)\n"
        "y = svc.create_invoice(2)\n"
    )
    wildcard_other = "from other import *\nz = create_invoice(1)\n"
    other_attr = "import other\nw = other.create_invoice(1)\n"
    out = _rename(
        tmp_path,
        {
            "service.py": SERVICE,
            "other.py": other,
            "mixed.py": mixed,
            "wildcard_other.py": wildcard_other,
            "other_attr.py": other_attr,
        },
        ("service.py", 0, 6),
        "issue_invoice",
    )

    assert out["service.py"] == "def issue_invoice(total: int) -> int:\n    return total + 1\n"
    assert out["mixed.py"] == (
        "from other import value as create_invoice\n"
        "import service as svc\n"
        "x = create_invoice(1)\n"
        "y = svc.issue_invoice(2)\n"
    )
    assert out["wildcard_other.py"] == wildcard_other
    assert out["other_attr.py"] == other_attr


def test_native_rename_preserves_shadowed_parameter_local_and_unrelated_attribute(
    tmp_path: Path,
) -> None:
    src = (
        "def issue(x):\n"
        "    return x + 1\n"
        "def wrapper(issue):\n"
        "    return issue(1)\n"
        "def local_shadow():\n"
        "    issue = lambda v: v\n"
        "    return issue(2)\n"
        "def attr_user(obj):\n"
        "    return obj.issue(3)\n"
        "result = issue(4)\n"
    )
    out = _rename(
        tmp_path,
        {"service.py": src},
        ("service.py", 0, 4),
        "create",
    )

    assert out["service.py"] == (
        "def create(x):\n"
        "    return x + 1\n"
        "def wrapper(issue):\n"
        "    return issue(1)\n"
        "def local_shadow():\n"
        "    issue = lambda v: v\n"
        "    return issue(2)\n"
        "def attr_user(obj):\n"
        "    return obj.issue(3)\n"
        "result = create(4)\n"
    )


def test_native_rename_refuses_two_definitions_in_same_python_file_fail_closed(
    tmp_path: Path,
) -> None:
    src = (
        "def create_invoice(x):\n"
        "    return x\n\n"
        "class Billing:\n"
        "    def create_invoice(self, x):\n"
        "        return x + 1\n"
    )
    edit = _rename_raw(
        tmp_path,
        {"service.py": src},
        ("service.py", 0, 4),
        "issue_invoice",
    )
    assert edit is None


def test_native_rename_refuses_syntax_broken_file_with_bare_reference_fail_closed(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    service = tmp_path / "service.py"
    broken = tmp_path / "broken.py"
    service.write_text("def create_invoice(x):\n    return x\n", encoding="utf-8")
    # Syntax-broken file on disk with a bare reference and NO `import` keyword.
    broken.write_text("value = create_invoice(\n", encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    service_uri = _open(server, service)

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=service_uri),
            position=Position(line=0, character=4),
            new_name="issue_invoice",
        ),
    )
    assert edit is None


def test_read_confined_file_text_rejects_escaped_opened_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import lsp_rename_spans

    root = (tmp_path / "repo").resolve()
    root.mkdir()
    inside = root / "mod.py"
    inside.write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 2\n", encoding="utf-8")

    positive = lsp_rename_spans.read_confined_file_text(inside, root.resolve())
    assert positive == (inside.resolve(), "x = 1\n")

    def _raise_escaped(*_args: object, **_kwargs: object) -> bytes:
        raise OSError(f"confined opened directory path changed: {outside}")

    monkeypatch.setattr(lsp_rename_spans, "read_confined", _raise_escaped)
    assert lsp_rename_spans.read_confined_file_text(inside, root.resolve()) is None


def test_native_rename_refuses_function_local_target_module_import_fail_closed(
    tmp_path: Path,
) -> None:
    consumer = "def run():\n    import service as svc\n    return svc.issue(2)\n"
    edit = _rename_raw(
        tmp_path,
        {
            "service.py": "def issue(x):\n    return x + 1\n",
            "consumer.py": consumer,
        },
        ("service.py", 0, 4),
        "create",
    )
    assert edit is None


def test_native_rename_renames_global_in_class_body_comprehension(
    tmp_path: Path,
) -> None:
    src = (
        "def issue(x):\n"
        "    return x + 1\n\n"
        "class Box:\n"
        "    issue = 99\n"
        "    values = [issue(x) for x in [0, 1]]\n"
        "    fn = lambda x: issue(x)\n"
    )
    out = _rename(
        tmp_path,
        {"service.py": src},
        ("service.py", 0, 4),
        "create",
    )

    assert out["service.py"] == (
        "def create(x):\n"
        "    return x + 1\n\n"
        "class Box:\n"
        "    issue = 99\n"
        "    values = [create(x) for x in [0, 1]]\n"
        "    fn = lambda x: create(x)\n"
    )
    _write_applied_and_run_python(
        tmp_path,
        out,
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import service; "
            "assert service.Box.issue == 99; "
            "assert service.Box.values == [1, 2]; "
            "assert service.Box.fn(4) == 5"
        ),
    )


def test_native_rename_preserves_match_case_pattern_captures_and_guards(
    tmp_path: Path,
) -> None:
    src = (
        "class issue:\n"
        "    def __init__(self, x):\n"
        "        self.x = x\n\n"
        "def match_class(val):\n"
        "    match val:\n"
        "        case issue(x=v):\n"
        "            return v\n"
        "    return 0\n\n"
        "def inspect_val(val):\n"
        "    match val:\n"
        "        case issue if issue > 0:\n"
        "            result = issue\n"
        "            return result\n"
        "    return 0\n\n"
        "out = issue(10).x\n"
    )
    out = _rename(
        tmp_path,
        {"service.py": src},
        ("service.py", 0, 6),
        "create",
    )

    assert out["service.py"] == (
        "class create:\n"
        "    def __init__(self, x):\n"
        "        self.x = x\n\n"
        "def match_class(val):\n"
        "    match val:\n"
        "        case create(x=v):\n"
        "            return v\n"
        "    return 0\n\n"
        "def inspect_val(val):\n"
        "    match val:\n"
        "        case issue if issue > 0:\n"
        "            result = issue\n"
        "            return result\n"
        "    return 0\n\n"
        "out = create(10).x\n"
    )
    _write_applied_and_run_python(
        tmp_path,
        out,
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import service; "
            "assert service.match_class(service.create(7)) == 7; "
            "assert service.inspect_val(1) == 1; "
            "assert service.out == 10"
        ),
    )


def test_native_rename_preserves_walrus_bound_lambda_local(
    tmp_path: Path,
) -> None:
    src = "def issue(x):\n    return x + 1\n\nfn = lambda x: (issue := x) + issue\nout = issue(5)\n"
    out = _rename(
        tmp_path,
        {"service.py": src},
        ("service.py", 0, 4),
        "create",
    )

    assert out["service.py"] == (
        "def create(x):\n    return x + 1\n\nfn = lambda x: (issue := x) + issue\nout = create(5)\n"
    )
    _write_applied_and_run_python(
        tmp_path,
        out,
        (
            "import sys; "
            f"sys.path.insert(0, {str(tmp_path)!r}); "
            "import service; "
            "assert 'issue' in service.fn.__code__.co_varnames; "
            "assert service.fn(3) == 6; "
            "assert service.out == 6"
        ),
    )


def test_read_confined_file_text_and_rename_enforce_byte_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import lsp_rename_spans

    assert lsp_rename_spans.MAX_RENAME_FILE_BYTES == 2 * 1024 * 1024
    assert lsp_rename_spans.MAX_RENAME_TOTAL_BYTES == 32 * 1024 * 1024

    root = (tmp_path / "repo").resolve()
    root.mkdir()
    small_file = root / "small.py"
    small_file.write_text("x = 1\n" * 4, encoding="utf-8")
    large_file = root / "large.py"
    large_file.write_text("x = 1\n" * 30, encoding="utf-8")

    assert lsp_rename_spans.read_confined_file_text(small_file, root.resolve(), max_bytes=64) == (
        small_file.resolve(),
        "x = 1\n" * 4,
    )
    assert (
        lsp_rename_spans.read_confined_file_text(large_file, root.resolve(), max_bytes=64) is None
    )

    ws_file_cap = tmp_path / "ws_file_cap"
    ws_file_cap.mkdir()
    monkeypatch.setattr(lsp_rename_spans, "MAX_RENAME_FILE_BYTES", 256)
    assert (
        _rename_raw(
            ws_file_cap,
            {
                "service.py": "def issue(x):\n    return x + 1\n",
                "huge.py": "# " + ("a" * 300) + "\n",
            },
            ("service.py", 0, 4),
            "create",
        )
        is None
    )

    ws_total_cap = tmp_path / "ws_total_cap"
    ws_total_cap.mkdir()
    monkeypatch.setattr(lsp_rename_spans, "MAX_RENAME_FILE_BYTES", 256)
    monkeypatch.setattr(lsp_rename_spans, "MAX_RENAME_TOTAL_BYTES", 150)
    assert (
        _rename_raw(
            ws_total_cap,
            {
                "service.py": "def issue(x):\n    return x + 1\n" + ("# " + ("a" * 60) + "\n"),
                "consumer.py": "from service import issue\n" + ("# " + ("b" * 70) + "\n"),
            },
            ("service.py", 0, 4),
            "create",
        )
        is None
    )


def test_native_rename_refuses_global_with_local_import_or_match_capture_fail_closed(
    tmp_path: Path,
) -> None:
    ws_import = tmp_path / "ws_global_import"
    ws_import.mkdir()
    assert (
        _rename_raw(
            ws_import,
            {
                "service.py": (
                    "def issue(x):\n"
                    "    return x + 1\n\n"
                    "def mutate():\n"
                    "    global issue\n"
                    "    import math as issue\n"
                    "    return issue\n"
                ),
            },
            ("service.py", 0, 4),
            "create",
        )
        is None
    )

    ws_match = tmp_path / "ws_global_match"
    ws_match.mkdir()
    assert (
        _rename_raw(
            ws_match,
            {
                "service.py": (
                    "def issue(x):\n"
                    "    return x + 1\n\n"
                    "def mutate(val):\n"
                    "    global issue\n"
                    "    match val:\n"
                    "        case issue:\n"
                    "            return issue\n"
                ),
            },
            ("service.py", 0, 4),
            "create",
        )
        is None
    )


def test_native_rename_enforces_aggregate_limit_on_raw_crlf_disk_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import lsp_rename_spans

    ws = tmp_path / "ws_crlf_budget"
    ws.mkdir()
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    # Two CRLF files whose raw disk bytes sum to 93 (> 92) while LF-normalized bytes sum to 88 (<= 92).
    # Pre-fix: file 1 deducts 31 LF bytes (leaving 61 >= 60 raw bytes for file 2), so 93 raw bytes pass!
    svc_raw = b"def issue(x):\r\n    return x + 1\r\n"  # 33 raw bytes, 31 LF bytes
    cons_raw = (
        b"from service import issue\r\nresult = issue(1)\r\n# pad1234567\r\n"  # 60 raw, 57 LF
    )
    assert len(svc_raw) + len(cons_raw) == 93
    assert len(svc_raw.replace(b"\r\n", b"\n")) + len(cons_raw.replace(b"\r\n", b"\n")) == 88
    svc_path = ws / "service.py"
    cons_path = ws / "consumer.py"
    svc_path.write_bytes(svc_raw)
    cons_path.write_bytes(cons_raw)

    monkeypatch.setattr(lsp_rename_spans, "MAX_RENAME_FILE_BYTES", 256)
    monkeypatch.setattr(lsp_rename_spans, "MAX_RENAME_TOTAL_BYTES", 92)

    server = TensorGrepLSPServer("test", "v1")
    svc_uri = svc_path.resolve().as_uri()
    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=svc_uri),
            position=Position(line=0, character=4),
            new_name="create",
        ),
    )
    assert edit is None


def test_native_rename_fails_closed_on_unpaired_surrogate_in_open_buffer(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    svc_path = tmp_path / "service.py"
    svc_path.write_text("def issue(x):\n    return x + 1\n", encoding="utf-8")
    bad_path = tmp_path / "bad_buf.py"
    bad_path.write_text("x = 1\n", encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    svc_uri = _open(server, svc_path)
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=bad_path.resolve().as_uri(),
                language_id="python",
                version=1,
                text="def helper():\n    return '\ud800'\n",
            )
        ),
    )

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=svc_uri),
            position=Position(line=0, character=4),
            new_name="create",
        ),
    )
    assert edit is None


def test_read_confined_file_text_rejects_in_root_reparse_parent(
    tmp_path: Path,
) -> None:
    import os

    from tensor_grep.cli import lsp_rename_spans

    root = (tmp_path / "repo").resolve()
    real_dir = root / "real_pkg"
    real_dir.mkdir(parents=True)
    target = real_dir / "mod.py"
    target.write_text("def issue():\n    return 1\n", encoding="utf-8")

    # Positive control: real confined file passes.
    assert lsp_rename_spans.read_confined_file_text(target, root.resolve()) == (
        target.resolve(),
        "def issue():\n    return 1\n",
    )

    link_dir = root / "link_pkg"
    (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(real_dir), str(link_dir))
    else:
        link_dir.symlink_to(real_dir, target_is_directory=True)

    try:
        # In-root directory junction/symlink parent must be refused fail-closed.
        assert lsp_rename_spans.read_confined_file_text(link_dir / "mod.py", root.resolve()) is None

        # Native rename requested through the junction/symlink URI must also fail closed.
        server = TensorGrepLSPServer("test", "v1")
        link_uri = (link_dir / "mod.py").as_uri()
        edit = rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=link_uri),
                position=Position(line=0, character=4),
                new_name="create",
            ),
        )
        assert edit is None
    finally:
        if os.name == "nt":
            os.rmdir(link_dir)
        else:
            link_dir.unlink()


def test_native_rename_handles_sequential_class_body_rebinding(
    tmp_path: Path,
) -> None:
    ws_seq = tmp_path / "ws_class_seq"
    ws_seq.mkdir()
    out = _rename(
        ws_seq,
        {
            "service.py": "def issue():\n    return 1\n",
            "consumer.py": (
                "from service import issue\n\n"
                "class C:\n"
                "    before = issue()\n"
                "    issue = staticmethod(lambda: 2)\n"
                "    after = issue()\n"
            ),
        },
        ("service.py", 0, 4),
        "create",
    )
    assert out["service.py"] == "def create():\n    return 1\n"
    assert out["consumer.py"] == (
        "from service import create\n\n"
        "class C:\n"
        "    before = create()\n"
        "    issue = staticmethod(lambda: 2)\n"
        "    after = issue()\n"
    )
    _write_applied_and_run_python(
        ws_seq,
        out,
        "import consumer; assert consumer.C.before == 1; assert consumer.C.after == 2",
    )

    ws_cond = tmp_path / "ws_class_cond"
    ws_cond.mkdir()
    assert (
        _rename_raw(
            ws_cond,
            {
                "service.py": "def issue():\n    return 1\n",
                "consumer.py": (
                    "from service import issue\n\n"
                    "class C:\n"
                    "    if True:\n"
                    "        issue = staticmethod(lambda: 2)\n"
                    "    value = issue()\n"
                ),
            },
            ("service.py", 0, 4),
            "create",
        )
        is None
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 type syntax requires Python 3.12+")
def test_native_rename_treats_pep695_type_alias_and_type_params_as_shadows(
    tmp_path: Path,
) -> None:
    out = _rename(
        tmp_path,
        {
            "service.py": "def issue():\n    return 1\n",
            "consumer.py": (
                "from service import issue\n\n"
                "def f():\n"
                "    type issue = int\n"
                "    return issue\n\n"
                "def g[issue](x: issue) -> issue:\n"
                "    return x\n\n"
                "def h[issue](x: (lambda: issue)):\n"
                "    return x\n\n"
                "type Alias[issue] = list[issue]\n\n"
                "result = issue()\n"
            ),
        },
        ("service.py", 0, 4),
        "create",
    )
    assert out["consumer.py"] == (
        "from service import create\n\n"
        "def f():\n"
        "    type issue = int\n"
        "    return issue\n\n"
        "def g[issue](x: issue) -> issue:\n"
        "    return x\n\n"
        "def h[issue](x: (lambda: issue)):\n"
        "    return x\n\n"
        "type Alias[issue] = list[issue]\n\n"
        "result = create()\n"
    )
