from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from tensor_grep.cli import signal_cleanup
from tensor_grep.cli.checkpoint_store import undo_checkpoint
from tensor_grep.cli.process_containment import run_contained_command
from tensor_grep.cli.rustup_proxy import _which_in_dir
from tensor_grep.io.executable_paths import batch_argument_refusal
from tensor_grep.io.project_path import join_project_path
from tensor_grep.io.trusted_paths import (
    _abspath_beneath_or_equal as _abspath_beneath_or_equal,
)
from tensor_grep.io.trusted_paths import (
    _canonicalize_exec_parent as _canonicalize_exec_parent,
)
from tensor_grep.io.trusted_paths import (
    _distrusted_directories as _distrusted_directories,
)
from tensor_grep.io.trusted_paths import (
    _is_device_path as _is_device_path,
)
from tensor_grep.io.trusted_paths import (
    _is_network_path as _is_network_path,
)
from tensor_grep.io.trusted_paths import (
    _realpath as _realpath,
)
from tensor_grep.io.trusted_paths import (
    _same_directory as _same_directory,
)
from tensor_grep.io.trusted_paths import (
    _spellings as _spellings,
)
from tensor_grep.io.trusted_paths import (
    _strip_extended_length_prefix as _strip_extended_length_prefix,
)
from tensor_grep.io.trusted_paths import (
    _system_root as _system_root,
)
from tensor_grep.io.trusted_paths import (
    _unconfinable_reason as _unconfinable_reason,
)
from tensor_grep.io.trusted_paths import (
    _worktree_root as _worktree_root,
)
from tensor_grep.io.trusted_paths import (
    printable,
)
from tensor_grep.io.trusted_paths import (
    shadow_executable_refusal as shadow_executable_refusal,
)


@dataclass(frozen=True)
class RulesetScanPolicy:
    enabled: bool
    pack: str | None
    language: str | None
    baseline: str | None = None
    _baseline_payload: object | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ApplyPolicy:
    path: str
    version: int
    lint_cmd: str | None
    test_cmd: str | None
    ruleset_scan: RulesetScanPolicy | None
    on_failure: str
    timeout: int


class PolicyValidationError(ValueError):
    def __init__(self, message: str, *, details: list[dict[str, str]]) -> None:
        super().__init__(message)
        self.details = details


class PolicyCommandsNotAllowedError(PolicyValidationError):
    """A policy file defines ``lint_cmd``/``test_cmd`` (a shell-exec sink) but the
    caller has not opted into running validation commands.

    Audit HIGH (RCE): the MCP ``TG_MCP_ALLOW_VALIDATION_COMMANDS`` gate previously
    lived only in the ``tg_rewrite_apply`` wrapper and checked the *direct* lint_cmd/
    test_cmd arguments, so a policy JSON file that carried those commands slipped
    past it and reached ``subprocess`` in the default (gate-off) posture. Enforcement
    now lives here at the module boundary so every caller — not just the MCP wrapper
    — fails closed. Trusted callers (the local CLI apply path) opt in explicitly.
    """

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            details=[{"field": "lint_cmd/test_cmd", "message": message}],
        )


CommandRunner = Callable[[str, str, Path, int], dict[str, object]]
ScanRunner = Callable[[RulesetScanPolicy, Path, Path], dict[str, object]]

_FAILURE_ACTIONS = {"rollback", "warn", "fail"}
_MAX_TIMEOUT_SECONDS = 86_400  # far larger values overflow the OS wait calls
_getcwd = os.getcwd  # seam: tests stand in for a deleted current directory


def _policy_validation_error(*details: dict[str, str]) -> PolicyValidationError:
    return PolicyValidationError("Invalid apply policy.", details=list(details))


def _resolved_path(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _coerce_optional_string(
    value: object,
    *,
    field: str,
    allow_empty: bool = False,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _policy_validation_error({"field": field, "message": "must be a string or null"})
    if not value.strip() and not allow_empty:
        raise _policy_validation_error({"field": field, "message": "must not be empty"})
    return value


def _coerce_positive_int(value: object, *, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise _policy_validation_error({"field": field, "message": "must be a positive integer"})
    if value > _MAX_TIMEOUT_SECONDS:
        raise _policy_validation_error({
            "field": field,
            "message": f"must be at most {_MAX_TIMEOUT_SECONDS}",
        })
    return value


def _decode_json_object(text: str) -> dict[str, object]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _policy_validation_error({
            "field": "$",
            "message": f"must be valid JSON: {exc.msg}",
        }) from exc
    if not isinstance(payload, dict):
        raise _policy_validation_error({"field": "$", "message": "must be a JSON object"})
    return payload


def _load_json_object(path: Path) -> dict[str, object]:
    return _decode_json_object(path.read_text(encoding="utf-8"))


def _validate_ruleset_scan(
    value: object,
    *,
    policy_dir: Path,
    baseline_input: tuple[Path, dict[str, object]] | None = None,
) -> RulesetScanPolicy | None:
    from tensor_grep.cli.rule_packs import resolve_rule_pack

    if value is None:
        return None
    if not isinstance(value, dict):
        raise _policy_validation_error({
            "field": "ruleset_scan",
            "message": "must be an object or null",
        })

    enabled = value.get("enabled")
    if not isinstance(enabled, bool):
        raise _policy_validation_error({
            "field": "ruleset_scan.enabled",
            "message": "must be a boolean",
        })

    pack_value = value.get("pack")
    language_value = value.get("language")
    baseline_value = value.get("baseline")

    pack = None
    language = None
    if enabled or pack_value is not None:
        pack = _coerce_optional_string(pack_value, field="ruleset_scan.pack")
    if enabled or language_value is not None:
        language = _coerce_optional_string(language_value, field="ruleset_scan.language")

    baseline = _coerce_optional_string(
        baseline_value,
        field="ruleset_scan.baseline",
        allow_empty=False,
    )
    baseline_payload: object | None = None
    if baseline is not None:
        raw_baseline_path = Path(baseline).expanduser()
        if join_project_path(Path(policy_dir), str(raw_baseline_path)) is None:
            raise _policy_validation_error({
                "field": "ruleset_scan.baseline",
                "message": "baseline must stay inside the policy directory",
            })
        if baseline_input is not None:
            policy_dir = Path(os.path.abspath(policy_dir))
            expected_path = Path(
                os.path.abspath(
                    raw_baseline_path
                    if raw_baseline_path.is_absolute()
                    else policy_dir / raw_baseline_path
                )
            )
            baseline_path, baseline_payload = baseline_input
            if os.path.normcase(str(baseline_path)) != os.path.normcase(str(expected_path)):
                raise _policy_validation_error({
                    "field": "ruleset_scan.baseline",
                    "message": "bound baseline path does not match the policy",
                })
        else:
            baseline_path = (
                (policy_dir / raw_baseline_path).resolve()
                if not raw_baseline_path.is_absolute()
                else raw_baseline_path.resolve()
            )
        # Confine the baseline to the policy directory (round-7 fresh-eyes). Without this, an
        # absolute path, or a `..`-escaping relative path, bypasses the policy_dir anchor and
        # _load_json_object below reads an arbitrary JSON file -- a disclosure primitive when the
        # policy file itself is untrusted (e.g. committed in a cloned repo an agent applies).
        try:
            baseline_path.relative_to(
                policy_dir if baseline_input is not None else policy_dir.resolve()
            )
        except ValueError:
            raise _policy_validation_error({
                "field": "ruleset_scan.baseline",
                "message": (
                    "baseline path must be within the policy directory "
                    f"({policy_dir}): {baseline_path}"
                ),
            }) from None
        if baseline_input is None and not baseline_path.exists():
            raise _policy_validation_error({
                "field": "ruleset_scan.baseline",
                "message": f"baseline path does not exist: {baseline_path}",
            })
        if baseline_input is None:
            _load_json_object(baseline_path)
        baseline = str(baseline_path)

    if enabled:
        if pack is None:
            raise _policy_validation_error({
                "field": "ruleset_scan.pack",
                "message": "must be provided when enabled",
            })
        if language is None:
            raise _policy_validation_error({
                "field": "ruleset_scan.language",
                "message": "must be provided when enabled",
            })
        try:
            resolve_rule_pack(pack, language)
        except ValueError as exc:
            raise _policy_validation_error({
                "field": "ruleset_scan.pack",
                "message": str(exc),
            }) from exc

    return RulesetScanPolicy(
        enabled=enabled,
        pack=pack,
        language=language,
        baseline=baseline,
        _baseline_payload=baseline_payload,
    )


def load_apply_policy(
    policy_path: str,
    *,
    legacy_lint_cmd: str | None = None,
    legacy_test_cmd: str | None = None,
    allow_validation_commands: bool = True,
    _payload: dict[str, object] | None = None,
    _baseline_input: tuple[Path, dict[str, object]] | None = None,
) -> ApplyPolicy:
    """Load and validate an apply policy JSON file.

    ``allow_validation_commands`` gates the shell-exec sink: when False, a policy
    that defines ``lint_cmd``/``test_cmd`` fails closed with
    :class:`PolicyCommandsNotAllowedError` before any command can run. It defaults
    to True for the trusted local CLI path (a user who typed ``tg run --policy`` is
    trusted). Untrusted callers — the MCP surface — MUST pass the operator's opt-in
    (``_mcp_validation_commands_allowed()``); ``execute_rewrite_apply_json`` defaults
    this to False so a forgetful future caller also fails closed.
    """
    path = (
        Path(os.path.abspath(Path(policy_path).expanduser()))
        if _payload is not None
        else _resolved_path(policy_path)
    )
    if _payload is None:
        if not path.exists():
            raise FileNotFoundError(f"Policy file not found: {path}")
        payload = _load_json_object(path)
    else:
        payload = _payload
    required_fields = ["version", "lint_cmd", "test_cmd", "ruleset_scan", "on_failure"]
    missing_fields = [
        {"field": field, "message": "is required"}
        for field in required_fields
        if field not in payload
    ]
    if missing_fields:
        raise PolicyValidationError("Invalid apply policy.", details=missing_fields)

    version = payload.get("version")
    if version != 1:
        raise _policy_validation_error({"field": "version", "message": "must equal 1"})

    lint_cmd = _coerce_optional_string(payload.get("lint_cmd"), field="lint_cmd") or legacy_lint_cmd
    test_cmd = _coerce_optional_string(payload.get("test_cmd"), field="test_cmd") or legacy_test_cmd

    # Audit HIGH (RCE): fail closed before any command can run. A policy that only
    # performs a (safe) ruleset scan / rollback has lint_cmd == test_cmd == None and
    # is intentionally NOT blocked here — only the shell-exec sink is gated.
    if not allow_validation_commands and (lint_cmd is not None or test_cmd is not None):
        raise PolicyCommandsNotAllowedError(
            "This apply policy defines lint_cmd/test_cmd, which execute a shell "
            "command. That capability is disabled for this caller by default. On the "
            "MCP surface, set TG_MCP_ALLOW_VALIDATION_COMMANDS=1 in the server "
            "environment to opt in (the agent-safe edit loop does not require it)."
        )

    # Before an apply changes anything, not after.
    for key, command in (("lint_cmd", lint_cmd), ("test_cmd", test_cmd)):
        if command is not None:
            try:
                _parse_policy_command(command)
            except ValueError as exc:
                message = f"cannot be split into arguments: {exc}"
                raise _policy_validation_error({"field": key, "message": message}) from None

    on_failure = payload.get("on_failure")
    if not isinstance(on_failure, str) or on_failure not in _FAILURE_ACTIONS:
        raise _policy_validation_error({
            "field": "on_failure",
            "message": "must be one of rollback, warn, or fail",
        })

    timeout = (
        120
        if "timeout" not in payload
        else _coerce_positive_int(payload.get("timeout"), field="timeout")
    )
    ruleset_scan = _validate_ruleset_scan(
        payload.get("ruleset_scan"),
        policy_dir=path.parent,
        baseline_input=_baseline_input,
    )

    return ApplyPolicy(
        path=str(path),
        version=1,
        lint_cmd=lint_cmd,
        test_cmd=test_cmd,
        ruleset_scan=ruleset_scan,
        on_failure=on_failure,
        timeout=timeout,
    )


def _policy_root(path: str | Path, payload: dict[str, object]) -> Path:
    checkpoint_payload = payload.get("checkpoint")
    if isinstance(checkpoint_payload, dict):
        root = checkpoint_payload.get("root")
        if isinstance(root, str) and root.strip():
            return _resolved_path(root)
    resolved = _resolved_path(path)
    return resolved if resolved.is_dir() else resolved.parent


def _command_result(
    *,
    passed: bool,
    detail: str,
    exit_code: int | None = None,
    timed_out: bool = False,
    cleanup_verified: bool = True,
) -> dict[str, object]:
    payload: dict[str, object] = {"passed": passed, "detail": detail}
    if exit_code is not None:
        payload["exit_code"] = exit_code
    if timed_out:
        payload["timed_out"] = True
    if not cleanup_verified:
        payload["cleanup_verified"] = False
    return payload


def _summarize_command_output(name: str, stdout: str, stderr: str, exit_code: int) -> str:
    summary = stderr.strip() or stdout.strip()
    if summary:
        return summary
    return f"{name} command failed with exit code {exit_code}."


def _split_windows_command(command: str) -> list[str]:
    import ctypes
    from ctypes import wintypes

    argc = ctypes.c_int()
    shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    argv = shell32.CommandLineToArgvW(command, ctypes.byref(argc))
    if not argv:
        raise ValueError("unable to parse command line")
    try:
        return [argv[index] for index in range(argc.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)  # type: ignore[attr-defined]


def _unquoted_shell_operator(command: str) -> str | None:
    in_single_quote = False
    in_double_quote = False
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\" and not in_single_quote:
            escaped = True
            index += 1
            continue
        if char == "'" and not in_double_quote and os.name != "nt":
            in_single_quote = not in_single_quote
            index += 1
            continue
        if char == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
            index += 1
            continue
        if not in_single_quote and not in_double_quote:
            two_char = command[index : index + 2]
            if two_char in {"&&", "||"}:
                return two_char
            if char in {"|", ";", "&", "<", ">"}:
                return char
        index += 1
    return None


def _parse_policy_command(command: str) -> list[str]:
    stripped = command.strip()
    if not stripped:
        raise ValueError("command must not be empty")
    shell_operator = _unquoted_shell_operator(stripped)
    if shell_operator is not None:
        raise ValueError(
            f"shell control operator {shell_operator!r} is not supported; "
            "provide a single argv-style command"
        )
    if os.name == "nt":
        return _split_windows_command(stripped)
    return shlex.split(stripped, posix=True)


def _file_placeholder_present(command: str) -> bool:
    return "$file" in command or "{file}" in command


_FILE_PLACEHOLDER = re.compile(r"\$file|\{file\}")
# A file name made of these means the same inside code as outside it.
# ASCII on Windows, where a program may read its arguments in the ANSI code page.
_PLAIN_NAME = re.compile(r"[\w./\\:-]+", re.ASCII) if os.name == "nt" else re.compile(r"[\w./-]+")
# These run their arguments as commands or code; PowerShell and make go by prefix and suffix.
_WRAPPERS = {"cmd", "ssh", "wsl", "parallel", "watch", "just"}
# Modules that read a file named after them; `python -m` is no option in front of these.
# Checking and formatting tools that only read the files named to them, and what may stand between
# such a tool and the name: subcommands, and flags that take no value. The native program holds the
# same lists (rust_core/src/trusted_program.rs).
_CHECKING_TOOLS = frozenset(
    "eslint prettier stylelint biome tsc ruff black isort flake8 pylint mypy pyright bandit "
    "rustfmt gofmt golangci-lint clang-format clang-tidy shellcheck rubocop".split()
)
_BEFORE_THE_NAME = frozenset(
    "check format run lint ci -- --check --fix --strict --diff --write --quiet --verbose "
    "--no-cache".split()
)
_PYTHON = re.compile(r"(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?", re.IGNORECASE)
_READING_MODULES = frozenset(
    "py_compile compileall mypy ruff pytest flake8 pylint black isort pyright bandit".split()
)


def _fill_file_placeholders(argv: list[str], file_arg: str) -> list[str]:
    """Put the name into the already split arguments, in one pass."""
    return [_FILE_PLACEHOLDER.sub(lambda _: file_arg, argument) for argument in argv]


def _command_line(argv: list[str], inserted: str | None) -> str:
    """``argv`` as one line. On Windows a name that is not plain always stands in quotes: some
    programs expand or unquote a bare argument even when it has no space."""
    if os.name != "nt":
        return shlex.join(argv)
    parts = []
    for argument in argv:
        if argument == inserted and not _PLAIN_NAME.fullmatch(argument):
            # Backslashes before a quote, the closing one included, are doubled.
            escaped = re.sub(r'(\\*)"', r'\1\1\\"', argument)
            escaped = re.sub(r"(\\+)$", r"\1\1", escaped)
            parts.append(f'"{escaped}"')
        else:
            parts.append(subprocess.list2cmdline([argument]))
    return " ".join(parts)


def _breaks_out(character: str, mark: bytes) -> bool:
    """Whether ``mark`` can end an argument or be read as syntax. The wide space (U+3000) only
    becomes a space, and an argument that holds it is always quoted."""
    if mark == b" ":
        return character != "\u3000"
    return mark in b'"\\$`%&|<>^' or mark[0] < 32 or mark[0] == 127


def _changes_in_ansi(name: str, counts: Callable[[str, bytes], bool] | None = None) -> bool:
    """Whether the system ANSI code page, or 1252, turns a non-ASCII character of ``name`` into an
    ASCII character that is not a letter, a digit or ``?``."""
    if sys.platform != "win32":
        return False
    for character in name:
        if character.isascii():
            continue
        # One character at a time, so a double-byte code page's second byte is never counted.
        for form in (
            character.encode("mbcs", "replace"),
            codecs.code_page_encode(1252, character, "replace")[0],
        ):
            if len(form) == 1 and form.isascii() and not (form.isalnum() or form == b"?"):
                if counts is None or counts(character, form):
                    return True
    return False


def _base_name(argument: str) -> str:
    return re.split(r"[\\/]", argument)[-1]


def _runs_its_arguments(argument: str) -> bool:
    program = _base_name(argument).lower()
    program = re.sub(r"\.(exe|com|cmd|bat)$", "", program)
    return (
        program in _WRAPPERS
        or program.startswith(("pwsh", "powershell"))
        or program.endswith("make")
    )


def _reading_module(argv: list[str]) -> str | None:
    """MODULE of a ``python -m MODULE`` command, when it is one that only reads files."""
    if (
        len(argv) > 2
        and argv[1] == "-m"
        and argv[2] in _READING_MODULES
        and _PYTHON.fullmatch(_base_name(argv[0]))
    ):
        return argv[2]
    return None


def _runs_a_checking_module(template: list[str]) -> bool:
    """Whether ``-m`` with a listed module other than pytest stands anywhere, as in ``-B -m mypy``."""
    for argument, following in zip(template, [*template[1:], ""], strict=True):
        flags, has_m, attached = argument.partition("m")
        if has_m and flags.startswith("-") and not flags.startswith("--"):
            module = attached or following
            if module != "pytest" and module in _READING_MODULES:
                return True
    return False


def _needs_plain_name(argv: list[str]) -> bool:
    """For this split command, may the file name be anything (False) or only plain (True)?

    Anything only where each placeholder is a complete argument with, before it, no option, no
    ``eval`` and no program that runs its arguments.
    """
    options = ("-", "/") if os.name == "nt" else ("-",)
    module_flag = 1 if _reading_module(argv) else 0
    plain_only = False
    for index, argument in enumerate(argv):
        if _FILE_PLACEHOLDER.search(argument) and (
            plain_only or index == 0 or not _FILE_PLACEHOLDER.fullmatch(argument)
        ):
            return True
        plain_only = (
            plain_only
            or (argument.startswith(options) and not (module_flag and index == module_flag))
            or argument == "eval"
            or _runs_its_arguments(argument)
        )
    return False


def _takes_it_as_an_argument(argv: list[str]) -> bool:
    """Whether a known checking tool gets the name as an argument of its own: the program, or
    ``python -m`` with a checking module, then only ``_BEFORE_THE_NAME`` up to each
    placeholder."""
    program, arguments = argv[0], argv[1:]
    if _PYTHON.fullmatch(_base_name(program)):
        if "-m" not in arguments:
            return False
        at = arguments.index("-m")
        flags = {"-B", "-u", "-I", "-E", "-3"}
        module = arguments[at + 1 : at + 2]
        if not set(arguments[:at]) <= flags or not set(module) & _READING_MODULES:
            return False
        arguments = arguments[at + 2 :]
    elif re.sub(r"\.(exe|cmd)$", "", _base_name(program).lower()) not in _CHECKING_TOOLS:
        return False
    return all(
        _FILE_PLACEHOLDER.fullmatch(argument)
        and all(
            _FILE_PLACEHOLDER.fullmatch(before) or before in _BEFORE_THE_NAME
            for before in arguments[:index]
        )
        for index, argument in enumerate(arguments)
        if _FILE_PLACEHOLDER.search(argument)
    )


def _split_at_project(inserted: str, root: Path) -> tuple[str, str]:
    """``(above, below)``: ``below`` is what of the inserted name lies under the outermost of the
    repository root, ``root`` and the current folder. A ``.git`` does not show that the folders
    above it are the user's own, so it only adds to what is judged."""
    full = Path(os.path.abspath(os.path.join(root, inserted)))
    marked = [d for d in full.parents if any(os.path.exists(d / m) for m in (".git", ".jj"))]
    folders = [*marked[-1:], Path(os.path.abspath(root))]
    try:
        folders.append(Path.cwd())
    except OSError:  # deleted from under us
        pass
    holding = [folder for folder in folders if full.is_relative_to(folder)]
    if not holding:
        return "", inserted
    below = os.path.relpath(full, min(holding, key=lambda folder: len(folder.parts)))
    if len(below) >= len(inserted.removeprefix("./")):
        return "", inserted
    return inserted[: -len(below)], below


def _path_is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _policy_file_arg(path_value: object, *, working_root: Path) -> str | None:
    if not isinstance(path_value, (str, os.PathLike)):
        return None
    raw_path = Path(path_value)  # an edited file: a leading `~` is part of its name
    try:
        resolved = raw_path.resolve()
    except (OSError, RuntimeError):
        return None
    try:
        relative = resolved.relative_to(working_root.resolve()).as_posix()
    except ValueError:
        return str(resolved)
    # The name goes to a program as an argument, where a leading `-` reads as an option and `@`
    # as a file of options. Anything that does not start like a word is passed as ./name.
    # On Windows only an ASCII start counts: another may change in the ANSI code page.
    word = re.match(r"[\w.]", relative, re.ASCII if os.name == "nt" else 0)
    return relative if word else f"./{relative}"


def _edited_file_args(
    rewrite_payload: dict[str, object],
    *,
    target_path: Path,
    working_root: Path,
) -> list[str]:
    applied = _applied_files(rewrite_payload, target_path) or {}
    candidates: list[object] = [name for name, _digest_ in applied.values()]
    if not candidates and target_path.is_file() and _path_is_under(target_path, working_root):
        candidates.append(target_path)

    file_args: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        file_arg = _policy_file_arg(candidate, working_root=working_root)
        if file_arg is None or file_arg in seen:
            continue
        seen.add(file_arg)
        file_args.append(file_arg)
    return file_args


def _policy_command_instances(
    name: str,
    command: str,
    *,
    rewrite_payload: dict[str, object],
    target_path: Path,
    working_root: Path,
) -> tuple[list[tuple[str | None, str]], dict[str, object] | None]:
    if not _file_placeholder_present(command):
        return [(None, command)], None

    edited_files = _edited_file_args(
        rewrite_payload,
        target_path=target_path,
        working_root=working_root,
    )
    # An apply that lists its files and changed none has nothing to check.
    if not edited_files and _applied_files(rewrite_payload, target_path) != {}:
        return [], _command_result(
            passed=False,
            detail=f"{name} command uses a file placeholder but requires at least one edited file.",
        )

    # The command is split before the names go in, so each stays in its argument.
    try:
        argv = _parse_policy_command(command)
    except ValueError as exc:
        return [], _command_result(
            passed=False, detail=f"{name} command could not be parsed: {exc}."
        )
    return [
        (file, _command_line(_fill_file_placeholders(argv, file), file)) for file in edited_files
    ], None


def _search_path_without_cwd() -> str:
    """Build the ``path=`` string passed to ``shutil.which()``, with cwd-equivalent AND
    cwd-nested PATH entries stripped.

    Defense-in-depth only -- see the load-bearing guard in ``_run_policy_command``.
    On Python < 3.12 + Windows, ``shutil.which()`` unconditionally re-inserts the
    current working directory into its search regardless of the ``path=`` argument
    supplied here (``if curdir not in path: path.insert(0, curdir)`` runs no matter
    what; the ``NeedCurrentDirectoryForExePathW``-gated skip only landed in 3.12 --
    cpython#91558). So stripping "." from our own PATH cannot, by itself, stop that
    implicit prepend. It still closes a narrower, distinct vector: an untrusted
    entry planted directly in the *environment* PATH string itself (an explicit
    ``.`` / empty / cwd-resolving, OR cwd-nested, segment), rather than the implicit
    Windows search.

    codex audit H2 follow-up: originally only an entry resolving EXACTLY to cwd was
    stripped. An untrusted repo's own dependency-manager shim directory --
    ``<repo>/node_modules/.bin``, ``<repo>/.venv/Scripts``, and similar -- is an
    extremely common PATH entry (many build/lint tools prepend it) and is just as
    untrusted as cwd itself, so it must be stripped too. ``_path_is_under()`` covers
    both cases (it treats an exact match as trivially "under" itself as well as any
    depth of descendant), so the two checks collapse into one.
    """
    raw_path = os.environ.get("PATH", "")
    if not raw_path:
        return raw_path
    try:
        cwd = Path.cwd()
    except OSError:
        cwd = None
    filtered: list[str] = []
    for entry in raw_path.split(os.pathsep):
        stripped = entry.strip()
        if not stripped or stripped == os.curdir:
            continue
        if cwd is not None:
            try:
                if _path_is_under(Path(entry), cwd):
                    continue
            except (OSError, RuntimeError, ValueError):
                pass
        filtered.append(entry)
    return os.pathsep.join(filtered)


def _search_program(
    name: str, search: str, cwd: str | None, target: str | None
) -> tuple[str | None, str | None]:
    """``(program, None)`` for the first acceptable ``name`` on ``search``, else ``(None, notice)``."""
    repositories = _distrusted_directories(cwd, target)

    notice: str | None = None
    for entry in search.split(os.pathsep):
        directory = Path(entry.strip().strip('"'))
        # A relative or empty entry is never used; it is looked at only to report it.
        relative = not directory.is_absolute()
        if relative and cwd is None:
            continue
        # A name ending in .exe is exact; any other is tried with each PATHEXT suffix.
        if name.endswith(".exe"):
            exact = os.path.abspath(directory / name)
            found = exact if os.path.isfile(exact) and os.access(exact, os.X_OK) else None
        else:
            found = _which_in_dir(os.path.abspath(directory), name)
        if found is None:
            continue
        candidate = Path(os.path.abspath(found))
        reason = _refusal_reason(candidate, repositories)
        if reason is not None:
            shown = printable(str(candidate))
            notice = notice or f"ignored {name.removesuffix('.exe')} at {shown}: {reason}"
        elif not relative and not _is_in_directory(candidate, cwd):
            return str(candidate), None
    return None, notice


def _refusal_reason(candidate: Path, repositories: set[Path]) -> str | None:
    # A share or device path is refused even when no directory is distrusted.
    reason = _unconfinable_reason(candidate)
    if reason is None and any(shadow_executable_refusal(candidate, r) for r in repositories):
        return "inside the repository"
    return reason


def _is_in_directory(candidate: Path, cwd: str | None) -> bool:
    return cwd is not None and _same_directory(candidate.parent, Path(cwd))


def _lookup_directories(root: str | Path | None) -> tuple[str | None, str | None]:
    """The current directory and the directory being worked on (``root``, else the former)."""
    try:
        cwd: str | None = _getcwd()
    except OSError:  # deleted from under us: there is no current directory to distrust
        cwd = None
    if root is None:
        target = cwd
    elif os.path.isabs(root) or cwd is not None:
        target = os.path.abspath(root)
    else:
        target = None
    return cwd, target


def program_filter(root: str | Path | None = None) -> Callable[[str], bool]:
    """Whether an absolute program path may run against ``root``, by ``resolve_program``'s rule."""
    cwd, target = _lookup_directories(root)
    repositories = _distrusted_directories(cwd, target)
    return lambda program: (
        _refusal_reason(Path(program), repositories) is None
        and not _is_in_directory(Path(program), cwd)
    )


def resolve_program(
    name: str, root: str | Path | None = None, *, extra_directory: str | None = None
) -> tuple[str | None, str | None]:
    """``(program, None)`` from PATH, or ``(None, notice)`` when there is none to run.

    A program inside ``root`` (default: the current directory) or its working tree is not used,
    nor is one in the current directory itself, or in the current directory's working tree
    when that tree contains ``root``. ``notice`` says which one was passed over and why.
    Looked up afresh on every call, so a new ``.git`` or a repointed link is seen.
    ``extra_directory`` is searched after PATH.
    """
    cwd, target = _lookup_directories(root)
    search = os.environ.get("PATH", os.defpath)
    if extra_directory is not None:
        search = os.pathsep.join([search, extra_directory])
    return _search_program(name, search, cwd, target)


def resolve_git(root: str | Path | None = None) -> tuple[str | None, str | None]:
    """``resolve_program`` for git."""
    # Windows: ``.exe`` only, which is all a bare name ever launched there.
    return resolve_program("git.exe" if os.name == "nt" else "git", root)


def _run_policy_command(
    name: str, command: str, cwd: Path, timeout: int, inserted: str | None = None
) -> dict[str, object]:
    """Run one policy command. ``inserted`` is the file name for its placeholders, if any."""
    try:
        template = _parse_policy_command(command)
    except ValueError as exc:
        return _command_result(
            passed=False,
            detail=f"{name} command could not be parsed: {exc}.",
        )
    argv = template if inserted is None else _fill_file_placeholders(template, inserted)

    # CWE-427: resolve argv[0] against PATH to an absolute path BEFORE spawning. subprocess.run
    # with a relative argv[0] and cwd=<target repo> lets a shadow executable planted in the
    # untrusted repo (which Windows CreateProcess searches) pre-empt the real tool. Passing an
    # absolute PATH-resolved binary removes the cwd search; fail closed if the tool is not on PATH.
    #
    # audit #35 (CWE-427 refinement, Windows cwd shadow-exe): the resolve-to-absolute above is
    # INSUFFICIENT by itself on Windows. shutil.which() there searches the current working
    # directory regardless of what `path=` we pass, because WinAPI NeedCurrentDirectoryForExePath
    # returns True BY DEFAULT -- disabled only by the `NoDefaultCurrentDirectoryInExePath` env var
    # (the cpython#91558 / 3.12 change only made which() *consult* that API; the default cwd search
    # is live on 3.11/3.12/3.13/3.14). So this is a WINDOWS-ENV condition, NOT a Python-version one
    # -- do not weaken the guard below for any Python version. A bare "strip os.curdir from our own
    # PATH" is not load-bearing: which() re-adds cwd itself. Two things:
    #   1) _search_path_without_cwd() passes an explicit `path=` with empty/"."/cwd-resolving
    #      entries stripped, closing the narrower case where the *environment* PATH string
    #      itself carries such an entry; and
    #   2) reject the resolution outright if it lands inside the untrusted target root (`cwd`) --
    #      the load-bearing guard. It compares os.path.abspath, NOT Path.resolve: resolve() FOLLOWS
    #      symlinks, which let a `repo/tool.cmd -> repo/sub/evil.cmd` symlink land its parent
    #      OUTSIDE cwd and slip a parent==cwd check (caught by the adversarial security gate).
    #
    # codex audit H2 (CWE-427 further refinement): "lands inside cwd" means BENEATH cwd at any
    # depth, not merely "cwd is its immediate parent". An earlier version of this guard checked
    # `resolved_path.parent == untrusted_root`, which only catches a shadow planted directly at
    # the repo root -- a shadow resolved to `<repo>/nested/dir/tool.exe` has
    # `.parent == <repo>/nested/dir`, never equal to `<repo>`, so it slipped through to
    # subprocess.run. _abspath_beneath_or_equal() checks the full resolved_path (not just its
    # parent) against untrusted_root using relative-containment, so any depth is caught; it keeps
    # operating on the same abspath-only (non-symlink-following) resolved_path as before, so the
    # #453 symlink-escape fix above still holds.
    resolved_executable = shutil.which(argv[0], path=_search_path_without_cwd()) if argv else None
    if resolved_executable is None:
        return _command_result(
            passed=False,
            detail=f"{name} command executable {(argv[0] if argv else command)!r} was not found on PATH.",
        )
    resolved_path = Path(os.path.abspath(resolved_executable))

    refusal = shadow_executable_refusal(resolved_path, cwd)
    if refusal is None and not os.path.isabs(argv[0]):
        # A name, or a relative path, must not be answered from the current folder either.
        here = Path.cwd()
        if not program_filter(cwd)(str(resolved_path)) or (
            # expanduser, not Path.home(): with no home directory that raises, after the apply.
            here != Path(os.path.expanduser("~")) and _path_is_under(resolved_path.parent, here)
        ):
            refusal = (
                f"refusing {resolved_path}, found in the current folder or the project; to run a "
                "program outside the project, give its full path."
            )
    if refusal is not None:
        return _command_result(
            passed=False, detail=f"{name} command executable {argv[0]!r}: {refusal}"
        )
    if inserted is not None:
        above, below = _split_at_project(inserted, cwd)
        program = resolved_path.name.lower().rstrip(". ")
        cmd_exe = program in ("cmd", "cmd.exe")
        # cmd.exe reads the whole line; a batch file gets what is above the project as it is,
        # but `%`, which would be expanded.
        seen_by_cmd = inserted if cmd_exe or "%" in inserted else below
        refusal = batch_argument_refusal(str(resolved_path), [("edited file name", seen_by_cmd)])
        if refusal is not None:
            return _command_result(passed=False, detail=f"{name} command not run: {refusal}.")
        takes_it = _takes_it_as_an_argument(template)
        if takes_it and not cmd_exe and not program.endswith((".cmd", ".bat")):
            misread = _changes_in_ansi(below) or _changes_in_ansi(above, _breaks_out)
        else:
            misread = _changes_in_ansi(inserted)
        if misread:
            return _command_result(
                passed=False,
                detail=(
                    f"{name} command not run: the Windows ANSI code page turns a character of "
                    f"the file name {inserted!r} into a space or punctuation; rename it."
                ),
            )
        if takes_it:
            expands = any(mark in inserted for mark in ("$(", "${", "`"))
            unplain = expands or not _PLAIN_NAME.fullmatch(below)
        else:
            unplain = not _PLAIN_NAME.fullmatch(inserted)
        if unplain and _needs_plain_name(template):
            return _command_result(
                passed=False,
                detail=(
                    f"{name} command not run: the file name {inserted!r} is not plain. Put $file "
                    "before the tool's own options, as in eslint $file --fix; not for "
                    "interpreters such as python, node, sh, perl, php or ruby, which would run "
                    "the file. python -m mypy $file and a few other checking modules are accepted. "
                    "After eval, PowerShell, cmd, ssh, wsl, make, just, parallel or watch only "
                    "plain names are accepted."
                ),
            )
    # SENTINEL RETIREMENT (2026-08-01 backlog campaign): no `--` separator is inserted here,
    # deliberately. The CWE-88 argv-sentinel census is keyed on the artifact "OUR flags plus an
    # UNTRUSTED positional appended to a tool WE chose" (rg/ast-grep invocations). This argv is
    # the opposite shape: an operator-authored COMPLETE validation command; a blind `--` has no
    # defined semantics for an arbitrary command and can break it. The path-hijack half is
    # already closed above: argv[0] is resolved and refused if it shadows into the untrusted
    # repo. Do not "fix" this by adding a sentinel.
    argv = [str(resolved_path), *argv[1:]]
    command_line: list[str] | str = argv
    if os.name == "nt" and inserted is not None and not _PLAIN_NAME.fullmatch(inserted):
        command_line = _command_line(argv, inserted)

    # A wrapper the command starts must not take its helpers from the project folder.
    env = {**os.environ, "NoDefaultCurrentDirectoryInExePath": "1"}
    # Nor may `python -m` import a checker from it (3.11+). pytest needs the project importable.
    if _runs_a_checking_module(template):
        env["PYTHONSAFEPATH"] = "1"

    # The runner takes its cleanup slice, min(2s, budget / 5), out of the budget it is given;
    # add it back so the command still gets the whole configured timeout.
    try:
        completed = run_contained_command(
            command_line,  # type: ignore[arg-type]  # Popen takes a Windows command line
            timeout=timeout + min(2.0, timeout / 4),
            cwd=str(cwd),
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        return _command_result(
            passed=False,
            detail=f"Command timed out after {timeout}s.",
            timed_out=True,
        )
    except ChildProcessError as exc:  # it had started; must precede its base class, OSError
        return _command_result(
            passed=False,
            detail=f"{name} command: {exc}",
            cleanup_verified=not getattr(exc, "cleanup_unverified", False),
        )
    except OSError as exc:
        return _command_result(
            passed=False,
            detail=f"{name} command failed to start: {exc}",
        )
    except (RuntimeError, ValueError) as exc:
        # Unverified teardown, or an argument the OS cannot take (a NUL character, for example).
        # A failed check, not an exception, so on_failure applies.
        timed_out = isinstance(exc.__cause__, subprocess.TimeoutExpired)
        prefix = f"Command timed out after {timeout}s" if timed_out else f"{name} command failed"
        return _command_result(
            passed=False,
            detail=f"{prefix}: {exc}",
            timed_out=timed_out,
            cleanup_verified=not getattr(exc, "cleanup_unverified", False),
        )

    if completed.returncode == 0:
        return _command_result(passed=True, detail=f"{name} command succeeded.", exit_code=0)

    return _command_result(
        passed=False,
        detail=_summarize_command_output(
            name,
            # Universal newlines, as a text-mode capture produces.
            completed.stdout.replace("\r\n", "\n").replace("\r", "\n"),
            completed.stderr.replace("\r\n", "\n").replace("\r", "\n"),
            completed.returncode,
        ),
        exit_code=completed.returncode,
    )


def _run_ruleset_scan_policy(
    policy: RulesetScanPolicy,
    target_path: Path,
    _working_root: Path,
) -> dict[str, object]:
    from tensor_grep.cli.main import _run_ast_scan_payload
    from tensor_grep.cli.rule_packs import resolve_rule_pack

    if not policy.enabled:
        return _command_result(passed=True, detail="Ruleset scan disabled.")

    assert policy.pack is not None
    assert policy.language is not None
    ruleset_meta, rules = resolve_rule_pack(policy.pack, policy.language)
    scan_root = target_path if target_path.is_dir() else target_path.parent
    payload = _run_ast_scan_payload(
        {
            "config_path": f"builtin:{ruleset_meta['name']}",
            "root_dir": scan_root,
            "rule_dirs": [],
            "test_dirs": [],
            "language": ruleset_meta["language"],
        },
        rules,
        routing_reason="builtin-ruleset-scan",
        ruleset_name=ruleset_meta["name"],
        baseline_path=policy.baseline,
        baseline_payload=policy._baseline_payload,
    )
    raw_backends = payload.get("backends")
    backend_items = raw_backends if isinstance(raw_backends, list) else []
    backend_names = [item for item in backend_items if isinstance(item, str) and item.strip()]
    if backend_names and not {
        "AstBackend",
        "AstGrepWrapperBackend",
    }.intersection(backend_names):
        result = _command_result(
            passed=False,
            detail=(
                "Ruleset scan requires an AST backend; "
                f"resolved {', '.join(sorted(backend_names))}."
            ),
        )
        result["new_findings"] = 0
        result["ruleset"] = ruleset_meta["name"]
        result["language"] = ruleset_meta["language"]
        if policy.baseline is not None:
            result["baseline_path"] = policy.baseline
        return result
    baseline_summary = payload.get("baseline")
    if isinstance(baseline_summary, dict):
        new_findings = int(baseline_summary.get("new_findings", 0))
    else:
        findings = payload.get("findings")
        finding_rows = findings if isinstance(findings, list) else []
        new_findings = sum(
            1
            for finding in finding_rows
            if isinstance(finding, dict) and finding.get("status") == "new"
        )
    passed = new_findings == 0
    detail = (
        f"No new findings for ruleset {ruleset_meta['name']}."
        if passed
        else f"{new_findings} new finding(s) detected by ruleset {ruleset_meta['name']}."
    )
    result = _command_result(passed=passed, detail=detail)
    result["new_findings"] = new_findings
    result["ruleset"] = ruleset_meta["name"]
    result["language"] = ruleset_meta["language"]
    if policy.baseline is not None:
        result["baseline_path"] = policy.baseline
    return result


def _check_row(name: str, result: dict[str, object]) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": name,
        "passed": bool(result["passed"]),
        "detail": str(result["detail"]),
    }
    if "exit_code" in result:
        payload["exit_code"] = result["exit_code"]
    if result.get("timed_out"):
        payload["timed_out"] = True
    if result.get("cleanup_verified") is False:
        payload["cleanup_verified"] = False
    return payload


def _digest(path: Path) -> bytes | None:
    try:
        return hashlib.sha256(path.read_bytes()).digest()
    except OSError:
        return None


def _edit_digest(edit: dict[str, object], key: str) -> bytes | None:
    value = edit.get(key)
    try:
        return bytes.fromhex(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _applied_files(
    payload: dict[str, object], target_path: Path
) -> dict[Path, tuple[str, bytes | None]] | None:
    """The files this apply rewrote: the name the apply gave, and the content it wrote.

    ``None`` when the apply does not say which files it changed.
    """
    plan = payload.get("plan")
    listed = [payload.get("edits"), plan.get("edits") if isinstance(plan, dict) else None]
    edits = [edit for edits in listed if isinstance(edits, list) for edit in edits]
    if not any(isinstance(edits, list) for edits in listed):
        if not target_path.is_file():
            return None
        edits = [{"file": target_path}]
    files: dict[Path, tuple[str, bytes | None]] = {}
    for edit in edits:
        name = (edit.get("file") or edit.get("path")) if isinstance(edit, dict) else None
        if not isinstance(name, (str, os.PathLike)):
            return None
        written = _edit_digest(edit, "expected_file_sha256")
        if written is not None and written == _edit_digest(edit, "planned_file_sha256"):
            continue  # the rewrite left this file as it was
        # The form undo_checkpoint gives its targets: resolved folder, leaf as named.
        located = Path(name).parent.resolve() / Path(name).name
        # Without the apply's own digest, what is on disk before the first check has to do.
        files.setdefault(located, (str(name), written or _digest(located)))
    return files


def _rollback_summary(
    *,
    payload: dict[str, object],
    path: str,
    applied: dict[Path, tuple[str, bytes | None]] | None,
) -> dict[str, object]:
    """Put back the files this apply rewrote, unless someone has changed them since.

    Nothing else in the checkpoint is touched: a check can run for minutes, and whatever another
    program wrote meanwhile is not this apply's to undo.
    """
    checkpoint_payload = payload.get("checkpoint")
    checkpoint_id = None
    if isinstance(checkpoint_payload, dict):
        raw_checkpoint_id = checkpoint_payload.get("checkpoint_id")
        if isinstance(raw_checkpoint_id, str) and raw_checkpoint_id.strip():
            checkpoint_id = raw_checkpoint_id
    if checkpoint_id is None:
        return {"performed": False}
    if applied is None:
        return {"performed": False, "checkpoint_id": checkpoint_id}

    summary: dict[str, object] = {
        "performed": True,
        "checkpoint_id": checkpoint_id,
        "restored_files": 0,
        "removed_paths": 0,
    }
    if not applied:
        return summary
    # undo_checkpoint compares each file with its digest as it reads it for the restore, and
    # takes out of `ours` what does not match or what the checkpoint does not hold.
    ours = {
        os.path.normcase(str(located)): digest
        for located, (_name, digest) in applied.items()
        if digest is not None
    }
    try:
        # `path`, as given to create_checkpoint: a file's folder can detect another mode.
        undone = undo_checkpoint(checkpoint_id, path, only_rewritten=ours)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"performed": False, "checkpoint_id": checkpoint_id, "error": type(exc).__name__}
    summary.update(restored_files=undone.restored_files, mode=undone.mode, root=undone.root)
    conflicts = sorted(
        name
        for located, (name, _digest_) in applied.items()
        if os.path.normcase(str(located)) not in ours
    )
    if conflicts:
        summary["conflicts"] = conflicts
        summary["performed"] = bool(ours)
    return summary


def evaluate_apply_policy(
    rewrite_payload: dict[str, object],
    policy: ApplyPolicy,
    *,
    path: str,
    run_command_fn: CommandRunner | None = None,
    scan_runner_fn: ScanRunner | None = None,
) -> tuple[dict[str, object], int]:
    """Run the policy's checks. An interrupted check rolls back like a failed one."""

    def evaluate() -> tuple[dict[str, object], int]:
        return _run_apply_policy(
            rewrite_payload,
            policy,
            path=path,
            run_command_fn=run_command_fn,
            scan_runner_fn=scan_runner_fn,
        )

    if policy.on_failure != "rollback":
        return evaluate()
    applied = _applied_files(rewrite_payload, _resolved_path(path))  # before any check runs
    with signal_cleanup.restoring():
        try:
            signal_cleanup.end_hold()  # a signal that came while the rewrite was being written
            result = evaluate()
        except (KeyboardInterrupt, SystemExit):
            with signal_cleanup.restoring(finish=True):
                _report_interrupted(
                    _rollback_summary(payload=rewrite_payload, path=path, applied=applied)
                )
            raise
        signal_cleanup.end_hold()  # a signal that came while failed checks were rolled back
    return result


def _report_interrupted(summary: dict[str, object]) -> None:
    if summary.get("performed") and not summary.get("conflicts"):
        note = f"rolled back: restored {summary['restored_files']} file(s)"
    else:
        note = "rollback incomplete; see `tg checkpoint list`"
    if "checkpoint_id" in summary:
        note += f" (checkpoint {summary['checkpoint_id']})"
    with suppress(OSError):  # a closed terminal
        print(f"tensor-grep: interrupted; {note}.", file=sys.stderr, flush=True)


def _run_apply_policy(
    rewrite_payload: dict[str, object],
    policy: ApplyPolicy,
    *,
    path: str,
    run_command_fn: CommandRunner | None = None,
    scan_runner_fn: ScanRunner | None = None,
) -> tuple[dict[str, object], int]:
    payload = dict(rewrite_payload)
    working_root = _policy_root(path, payload)
    target_path = _resolved_path(path)
    # Before any check runs: a check, or anyone else, may change these files while it does.
    applied = _applied_files(payload, target_path) if policy.on_failure == "rollback" else None
    run_command = run_command_fn or _run_policy_command
    scan_runner = scan_runner_fn or _run_ruleset_scan_policy

    checks: list[dict[str, object]] = []
    failures = False

    def run_and_record(name: str, result: dict[str, object], *, top_level_key: str) -> bool:
        nonlocal failures
        payload[top_level_key] = dict(result)
        checks.append(_check_row(name, result))
        failed = not bool(result["passed"])
        failures = failures or failed
        return failed

    def run_command_group(name: str, command: str, *, top_level_key: str) -> bool:
        instances, expansion_error = _policy_command_instances(
            name,
            command,
            rewrite_payload=payload,
            target_path=target_path,
            working_root=working_root,
        )
        if expansion_error is not None:
            return run_and_record(name, expansion_error, top_level_key=top_level_key)
        if len(instances) == 1 and instances[0][0] is None:
            return run_and_record(
                name,
                run_command(name, instances[0][1], working_root, policy.timeout),
                top_level_key=top_level_key,
            )

        per_file_results: list[dict[str, object]] = []
        for file_arg, expanded_command in instances:
            # The built-in runner splits the operator's command and then inserts the name; an
            # injected runner keeps its four arguments and gets the filled command line.
            if run_command is _run_policy_command:
                raw = _run_policy_command(
                    name, command, working_root, policy.timeout, inserted=file_arg
                )
            else:
                raw = run_command(name, expanded_command, working_root, policy.timeout)
            result = dict(raw)
            result["file"] = file_arg
            result["command"] = expanded_command
            per_file_results.append(result)
            if not bool(result.get("passed")) and policy.on_failure in {"rollback", "fail"}:
                break

        failed_results = [result for result in per_file_results if not bool(result.get("passed"))]
        aggregate: dict[str, object] = {
            "passed": not failed_results,
            "detail": (
                f"{name} command succeeded for {len(per_file_results)} file(s)."
                if not failed_results
                else f"{len(failed_results)} of {len(per_file_results)} {name} command(s) failed."
            ),
            "file_count": len(instances),
            "attempted_count": len(per_file_results),
            "failed_count": len(failed_results),
            "results": per_file_results,
        }
        for result in failed_results:
            if "exit_code" in result:
                aggregate["exit_code"] = result["exit_code"]
                break
        if any(result.get("timed_out") for result in per_file_results):
            aggregate["timed_out"] = True
        if any(result.get("cleanup_verified") is False for result in per_file_results):
            aggregate["cleanup_verified"] = False
        return run_and_record(name, aggregate, top_level_key=top_level_key)

    if policy.lint_cmd is not None:
        if run_command_group(
            "lint",
            policy.lint_cmd,
            top_level_key="lint_result",
        ) and policy.on_failure in {"rollback", "fail"}:
            pass
        else:
            if policy.test_cmd is not None:
                if run_command_group(
                    "test",
                    policy.test_cmd,
                    top_level_key="test_result",
                ) and policy.on_failure in {"rollback", "fail"}:
                    pass
                else:
                    if policy.ruleset_scan is not None and policy.ruleset_scan.enabled:
                        run_and_record(
                            "scan",
                            scan_runner(policy.ruleset_scan, target_path, working_root),
                            top_level_key="scan_result",
                        )
            elif policy.ruleset_scan is not None and policy.ruleset_scan.enabled:
                run_and_record(
                    "scan",
                    scan_runner(policy.ruleset_scan, target_path, working_root),
                    top_level_key="scan_result",
                )
    else:
        if policy.test_cmd is not None:
            if run_command_group(
                "test",
                policy.test_cmd,
                top_level_key="test_result",
            ) and policy.on_failure in {"rollback", "fail"}:
                pass
            else:
                if policy.ruleset_scan is not None and policy.ruleset_scan.enabled:
                    run_and_record(
                        "scan",
                        scan_runner(policy.ruleset_scan, target_path, working_root),
                        top_level_key="scan_result",
                    )
        elif policy.ruleset_scan is not None and policy.ruleset_scan.enabled:
            run_and_record(
                "scan",
                scan_runner(policy.ruleset_scan, target_path, working_root),
                top_level_key="scan_result",
            )

    if failures:
        if policy.on_failure == "warn":
            action_taken = "warn"
            exit_code = 0
        elif policy.on_failure == "rollback":
            signal_cleanup.hold()  # no interruption until the files are back
            rollback_summary = _rollback_summary(payload=payload, path=path, applied=applied)
            payload["rollback"] = rollback_summary
            # H8: only report "rollback" when a checkpoint actually restored the working
            # tree. _rollback_summary returns {"performed": False} when there's no usable
            # checkpoint_id -- reporting "rollback" in that case would tell an agent the
            # failed edit was reverted when it is still on disk (a phantom-rollback receipt).
            action_taken = (
                "rollback_incomplete"
                if rollback_summary.get("conflicts")
                else "rollback"
                if rollback_summary.get("performed")
                else "rollback_unavailable"
            )
            exit_code = 1
        else:
            action_taken = "fail"
            exit_code = 1
    else:
        action_taken = "none"
        exit_code = 0
        if policy.on_failure == "rollback" and "checkpoint" in payload:
            checkpoint_payload = payload.get("checkpoint")
            checkpoint_id = None
            if isinstance(checkpoint_payload, dict):
                raw_checkpoint_id = checkpoint_payload.get("checkpoint_id")
                if isinstance(raw_checkpoint_id, str) and raw_checkpoint_id.strip():
                    checkpoint_id = raw_checkpoint_id
            if checkpoint_id is not None:
                payload["rollback"] = {"performed": False, "checkpoint_id": checkpoint_id}

    payload["policy_result"] = {
        "policy_path": policy.path,
        "checks": checks,
        "all_passed": not failures,
        "action_taken": action_taken,
    }
    return payload, exit_code
