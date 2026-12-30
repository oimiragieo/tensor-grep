"""C20-D1-F1: the trusted local CLI must be able to apply rewrites on POSIX.

The native ``tg`` child is a stand-in (a script named ``run`` executed by this interpreter), so the
real Python front half, argv builder and containment spawn run on every platform without a binary.
"""

import io
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import ast_workflows, mcp_server, process_containment
from tensor_grep.core.result import MatchLine, SearchResult

_FAKE_NATIVE = """\
import json, sys
from pathlib import Path
argv = sys.argv[1:]
replacement = argv[argv.index("--rewrite") + 1]
pattern, path = argv[-2:]
if "--apply" in argv:
    target = Path(path)
    target.write_bytes(target.read_bytes().replace(pattern.encode(), replacement.encode()))
print(json.dumps({"total_edits": 1, "edits": []}))
"""

_HINT = "failed files may already have been modified; check them before retrying"
_APPLY_HINT = "Files may already have been modified; check them and run tg_rewrite("

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="Windows has a Job Object")


@pytest.fixture
def target(tmp_path, monkeypatch) -> Path:
    (tmp_path / "run").write_text(_FAKE_NATIVE, encoding="utf-8")
    source = tmp_path / "sample.py"
    source.write_bytes(b"return 1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TG_MCP_ROOT", raising=False)
    monkeypatch.setattr(
        mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: (Path(sys.executable), None)
    )

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            return SearchResult(
                matches=[MatchLine(line_number=1, text="return 1", file=str(source))],
                matched_file_paths=[str(source)],
                total_files=1,
                total_matches=1,
            )

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    return source


def _run(target: Path, path: Path | None = None, **kwargs) -> int:
    return ast_workflows.run_command(
        "return 1", str(path or target.parent), rewrite="return 2", lang="python", **kwargs
    )


@pytest.mark.parametrize("answer", ["y\n", "a\n"])
def test_interactive_yes_applies_the_rewrite(target, monkeypatch, capsys, answer):
    monkeypatch.setattr("sys.stdin", io.StringIO(answer))

    assert _run(target, interactive=True) == 0

    assert target.read_bytes() == b"return 2\n"
    assert "Successfully applied rewrites to 1 files." in capsys.readouterr().out


def test_non_interactive_python_door_apply(target):
    assert _run(target, path=target, apply=True) == 0
    assert target.read_bytes() == b"return 2\n"


def test_failed_apply_prints_no_success_line(target, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    monkeypatch.setattr(
        ast_workflows, "execute_rewrite_apply_json", lambda **kwargs: ('{"error": "x"}', 1)
    )

    assert _run(target, interactive=True) == 1

    captured = capsys.readouterr()
    assert "Successfully" not in captured.out + captured.err
    assert "Rewrite apply failed for 1 of 1 files; 0 succeeded" in captured.err
    assert _HINT in captured.err


@posix_only
@pytest.mark.parametrize("option", ["lint_cmd", "test_cmd"])
def test_interactive_with_validation_command_refuses_before_prompting(
    target, monkeypatch, capsys, option
):
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("prompted before refusing"))

    assert _run(target, interactive=True, **{option: "true"}) == 2

    assert target.read_bytes() == b"return 1\n"
    assert "POSIX" in capsys.readouterr().err


@posix_only
@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # untrusted (MCP) caller: unchanged, always requires the whole tree
        {"trusted_local_cli": True, "test_cmd": "true", "allow_validation_commands": True},
    ],
)
def test_containment_still_required_for_untrusted_or_validating_apply(target, kwargs):
    payload, exit_code = mcp_server.execute_rewrite_apply_json(
        pattern="return 1", replacement="return 2", lang="python", path=str(target), **kwargs
    )

    assert exit_code == 1
    assert '"code": "execution_failed"' in payload
    assert target.read_bytes() == b"return 1\n"


@pytest.mark.parametrize("interactive", [True, False])
@pytest.mark.parametrize(
    "error, may_have_written",
    [
        (RuntimeError("process tree cleanup failed: x"), True),
        (subprocess.TimeoutExpired("tg", 1), True),
        (OSError("never launched"), False),
    ],
)
def test_failed_native_apply_is_reported_not_raised(
    target, monkeypatch, capsys, interactive, error, may_have_written
):
    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(process_containment, "run_contained_command", boom)
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    mode = {"interactive": True} if interactive else {"apply": True, "path": target}

    assert _run(target, **mode) == 1

    captured = capsys.readouterr()
    assert '"code": "execution_failed"' in captured.out + captured.err
    if interactive:
        assert "Rewrite apply failed for 1 of 1 files; 0 succeeded" in captured.err
        assert _HINT in captured.err
    else:
        assert (_APPLY_HINT in captured.out) is may_have_written


@pytest.mark.parametrize(
    "case, full_tree",
    [
        ("local", False),
        ("lint_cmd", True),
        ("test_cmd", True),
        ("primary_authorization", True),
        ("untrusted", True),
        ("mcp_tool", True),
    ],
)
def test_which_applies_require_the_full_process_tree(target, monkeypatch, case, full_tree):
    seen: list[bool] = []

    def capture(command, **kwargs):
        if "--apply" in command:
            seen.append(kwargs["require_full_tree"])
        return subprocess.CompletedProcess(command, 0, b'{"total_edits": 1, "edits": []}', b"")

    monkeypatch.setattr(process_containment, "run_contained_command", capture)
    request = {
        "pattern": "return 1",
        "replacement": "return 2",
        "lang": "python",
        "path": str(target),
    }
    if case == "mcp_tool":
        mcp_server.tg_rewrite_apply(**request)
    else:
        options: dict = {"trusted_local_cli": True, "allow_validation_commands": True}
        if case in {"lint_cmd", "test_cmd"}:
            options[case] = "true"
        elif case == "primary_authorization":
            monkeypatch.setattr(
                "tensor_grep.cli.mcp_rewrite_tools._primary_path_authorization_json",
                lambda auth: "{}",
            )
            monkeypatch.setattr(
                "tensor_grep.cli.mcp_rewrite_tools._restore_primary_rewrite_paths",
                lambda out, auth: out,
            )
            options["primary_authorization"] = {"scope": str(target.parent)}
        elif case == "untrusted":
            del options["trusted_local_cli"]
        mcp_server.execute_rewrite_apply_json(**request, **options)

    assert seen == [full_tree]


@pytest.mark.parametrize("answers", ["", "y\n", None])  # None: standard input is closed
def test_end_of_input_stops_without_applying(target, monkeypatch, capsys, answers):
    second = target.with_name("other.py")
    second.write_bytes(b"return 1\n")

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            files = [str(target), str(second)]
            return SearchResult(
                matches=[MatchLine(line_number=1, text="return 1", file=f) for f in files],
                matched_file_paths=files,
                total_files=2,
                total_matches=2,
            )

    monkeypatch.setattr(
        ast_workflows, "_select_ast_backend_for_pattern", lambda c, p: AstGrepWrapperBackend()
    )
    monkeypatch.setattr("sys.stdin", None if answers is None else io.StringIO(answers))

    assert _run(target, interactive=True) == 2

    assert target.read_bytes() == second.read_bytes() == b"return 1\n"
    assert "nothing was applied" in capsys.readouterr().err
