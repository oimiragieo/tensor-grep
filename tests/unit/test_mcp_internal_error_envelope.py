"""An unexpected failure in any MCP tool answers in the format the caller asked for."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import mcp_batch_tools, mcp_server

_SECRET = "C:/private/secret-detail"
_CLI = Path(mcp_server.__file__).parent
_REGISTRARS = {"_register_tool", "_register_legacy_tool"}
_FORMAT_FLAGS = ("structured_json", "json_output")


def _tool_names() -> list[str]:
    """Every function decorated as a tool, including the legacy names not advertised by default."""
    names = set()
    for path in [*_CLI.glob("*.py"), *_CLI.glob("mcp/*.py")]:
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                getattr(d, "id", getattr(d, "attr", None)) in _REGISTRARS
                for d in node.decorator_list
            ):
                names.add(node.name)
    return sorted(names)


# tg_batch registers by call, not decorator; the advertised registry supplies it.
_TOOLS = sorted(
    set(_tool_names()) | {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
)


def _call_lines(function: Callable[..., Any], *, handler: int | None = None) -> set[int]:
    """Lines inside the tool's outer ``try`` that make a call, so could really raise there.

    ``handler`` narrows it to the body guarded by that nested ``except Exception``.
    """
    source = Path(function.__code__.co_filename).read_text(encoding="utf-8")
    node = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == function.__name__
    )
    outer = next(s for s in node.body if isinstance(s, ast.Try))
    scopes = outer.body if handler is None else _inner_handlers(function)[handler].body
    return {n.lineno for s in scopes for n in ast.walk(s) if isinstance(n, ast.Call)}


def _inner_handlers(function: Callable[..., Any]) -> list[ast.Try]:
    """Every ``try`` nested in the tool that answers ``Exception`` itself."""
    source = Path(function.__code__.co_filename).read_text(encoding="utf-8")
    node = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == function.__name__
    )
    outer = [s for s in node.body if isinstance(s, ast.Try)]
    return [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Try)
        and n not in outer
        and any(getattr(h.type, "id", None) == "Exception" for h in n.handlers)
    ]


def _call_with_internal_error(
    name: str, monkeypatch: pytest.MonkeyPatch, *, handler: int | None = None, **flags: bool
) -> str:
    """Call the real tool and raise on the first line it runs inside its outer ``try``."""
    tool = getattr(mcp_server, name)
    function = inspect.unwrap(tool)
    kwargs: dict[str, Any] = {
        p.name: "x" for p in inspect.signature(function).parameters.values() if p.default is p.empty
    }

    def local(frame: Any, event: str, arg: Any) -> Any:
        if event == "line" and frame.f_lineno in lines:
            raise RuntimeError(_SECRET)
        return local

    previous = sys.gettrace()
    if name == "tg_batch":  # no outer try of its own: fail its worker instead

        def fail(*args: Any, **kw: Any) -> str:
            raise RuntimeError(_SECRET)

        monkeypatch.setattr(mcp_batch_tools, "run_tg_batch", fail)
    else:
        lines = _call_lines(function, handler=handler)
        sys.settrace(lambda frame, event, arg: local if frame.f_code is function.__code__ else None)
    try:
        result = tool(**kwargs, **flags)
        if inspect.isawaitable(result):
            result = asyncio.run(result)
    finally:
        sys.settrace(previous)
    assert isinstance(result, str)
    assert _SECRET not in result
    return result


@pytest.mark.parametrize("name", _TOOLS)
def test_internal_error_is_a_json_envelope(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    payload = json.loads(_call_with_internal_error(name, monkeypatch))

    assert payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
    assert payload["error"]["code"] == "internal_error"
    assert payload["error"]["retryable"] is False
    assert "RuntimeError" in payload["error"]["message"]
    if name.startswith("tg_checkpoint"):  # documented: every checkpoint answer carries it
        assert payload["incomplete"]["status"] is True


@pytest.mark.parametrize(
    ("name", "handler"),
    [
        (name, index)
        for name in _TOOLS
        if name != "tg_batch"
        for index in range(len(_inner_handlers(inspect.unwrap(getattr(mcp_server, name)))))
    ],
)
def test_internal_error_from_an_inner_handler_says_it_is_not_retryable(
    name: str, handler: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    payload = json.loads(_call_with_internal_error(name, monkeypatch, handler=handler))

    if payload.get("error", {}).get("code") != "internal_error":
        pytest.skip("these arguments do not reach this handler")
    assert payload["error"]["retryable"] is False
    assert payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION


@pytest.mark.parametrize(
    ("name", "deeper"),
    [
        ("tg_rewrite_plan", "execute_rewrite_plan_json"),
        ("tg_rewrite_plan", "_produce_rewrite_plan_json"),
        ("tg_rewrite_diff", "_execute_rewrite_diff_command"),
    ],
)
def test_a_failure_below_the_rewrite_tools_says_it_is_not_retryable(
    name: str, deeper: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: (Path(sys.executable), None)
    )

    def fail(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError(_SECRET)

    monkeypatch.setattr(mcp_server, deeper, fail)
    mcp_audit_tools = sys.modules["tensor_grep.cli.mcp_audit_tools"]
    if deeper in vars(mcp_audit_tools):  # imported by name there
        monkeypatch.setattr(mcp_audit_tools, deeper, fail)

    result = getattr(mcp_server, name)(
        pattern="x = 1", replacement="x = 2", lang="python", path="a.py"
    )

    error = json.loads(result)["error"]
    assert (error["code"], error["retryable"]) == ("internal_error", False)


@pytest.mark.parametrize("citations", [True, False])
def test_one_failed_workspace_root_keeps_the_other_and_says_incomplete(
    citations: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        (root / "sample.txt").write_text("needle\n", encoding="utf-8")
    built: list[int] = []

    def second_root_fails(*args: Any, **kwargs: Any) -> str:
        built.append(1)
        if len(built) == 2:
            return mcp_server._sanitized_tool_error_text("tg_search", RuntimeError(_SECRET))
        return json.dumps({
            "citations": [{"path": "a/sample.txt", "start_line": 1, "end_line": 1}],
            "result_incomplete": False,
        })

    monkeypatch.setattr(mcp_server, "_tg_query_dispatch", second_root_fails)

    result = mcp_server.tg_query(
        action="text",
        pattern="needle",
        path=str(tmp_path),
        workspace_roots=[str(root) for root in roots],
        citations=citations,
        fixed_strings=True,
    )

    payload = json.loads(result)
    assert _SECRET not in result
    if citations:
        assert [c["path"] for c in payload["citations"]] == ["a/sample.txt"]
        assert payload["result_incomplete"] is True
        assert payload["omitted"] == 1
        assert str(roots[1]) in payload["incomplete_reason"]
    else:
        assert payload["incomplete"]["status"] is True


@pytest.mark.parametrize(
    ("name", "flag"),
    [
        (name, flag)
        for name in _TOOLS
        for flag in _FORMAT_FLAGS
        if flag in inspect.signature(getattr(mcp_server, name)).parameters
        # tg_explore's action handler answers JSON in both modes, as before.
        and name != "tg_explore"
    ],
)
def test_requested_text_stays_text(
    name: str, flag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = _call_with_internal_error(name, monkeypatch, **{flag: False})

    assert not result.lstrip().startswith("{")


@pytest.mark.parametrize(
    ("builder", "extra"),
    [
        ("_rewrite_error", {}),
        ("_audit_manifest_error", {}),
        ("_audit_history_error", {}),
        ("_audit_diff_error", {}),
        ("_review_bundle_error", {"routing_reason": "review-bundle-create"}),
        ("_agent_capsule_error", {"query": "x", "path": "."}),
    ],
)
def test_error_builders_mark_an_internal_error_not_retryable(
    builder: str, extra: dict[str, str]
) -> None:
    payload = json.loads(getattr(mcp_server, builder)("x", code="internal_error", **extra))

    assert payload["error"]["retryable"] is False


def _query_two_roots(tmp_path: Path, action: str, **options: Any) -> tuple[list[Path], str]:
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        (root / "sample.py").write_text("needle = 1\n", encoding="utf-8")
    result = mcp_server.tg_query(
        action=action,
        path=str(tmp_path),
        workspace_roots=[str(root) for root in roots],
        **options,
    )
    assert _SECRET not in result
    return roots, result


@pytest.mark.parametrize("citations", [True, False])
@pytest.mark.parametrize(
    ("action", "seam", "options"),
    [
        ("find", "_execute_find", {"query": "needle"}),
        ("ast", "Pipeline", {"pattern": "needle = $A", "lang": "python"}),
    ],
)
def test_a_root_that_fails_inside_the_real_tool_marks_the_answer_incomplete(
    action: str,
    seam: str,
    options: dict[str, str],
    citations: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    real, calls = getattr(mcp_server, seam), []

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(_SECRET)

    def second_root_fails(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) != 2:
            return real(*args, **kwargs)
        if seam != "Pipeline":
            return fail()
        # Fail the scan itself: a failing constructor is answered by a different handler.
        pipeline = real(*args, **kwargs)
        backend = pipeline.get_backend()
        monkeypatch.setattr(backend, "search", fail)
        monkeypatch.setattr(pipeline, "get_backend", lambda: backend)
        return pipeline

    monkeypatch.setattr(mcp_server, seam, second_root_fails)

    roots, result = _query_two_roots(tmp_path, action, citations=citations, **options)

    assert len(calls) == 2
    payload = json.loads(result)
    if citations:
        assert payload["result_incomplete"] is True
        assert str(roots[1]) in payload["incomplete_reason"]
    else:
        assert payload["results_by_root"][str(roots[1])]["error"]["code"] == "internal_error"
        assert payload["incomplete"]["status"] is True


def test_every_failed_workspace_root_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        mcp_server,
        "_tg_query_dispatch",
        lambda *args, **kwargs: mcp_server._sanitized_tool_error_text(
            "tg_search", RuntimeError(_SECRET)
        ),
    )

    roots, result = _query_two_roots(tmp_path, "text", pattern="needle", citations=True)

    payload = json.loads(result)
    assert payload["omitted"] == 2
    assert all(str(root) in payload["incomplete_reason"] for root in roots)
