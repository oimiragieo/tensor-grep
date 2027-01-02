from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from tensor_grep.backends.ast_backend import (
    is_native_ast_language,
    normalize_ast_language,
)
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli.ast_language_suffixes import _SUFFIX_CACHE as _SUFFIX_CACHE
from tensor_grep.cli.ast_run_language import _ASSUMED_PYTHON_NOTE, _found_no_edit, _run_language
from tensor_grep.cli.ast_workflow_rules import (
    _append_test_pattern_failure,
    _batch_search_snippets,
    _collect_candidate_files,
    _describe_ast_backend_mode,
    _describe_ast_backend_modes,
    _emit_ast_run_search_results,
    _inject_run_json_fields,
    _load_test_rule_index,
    _reject_constrained_rule,
    _rule_needs_ast_grep_wrapper,
    _safe_stdout_line,
    _stamp_ast_scan_incompleteness,
    _suffix_for_language,
)

# NOTE: several names below are re-exported (used only via `ast_workflows.X` from
# tests/other modules, not by any remaining code in this file) rather than
# genuinely unused -- each is imported `as` itself so ruff's F401 recognizes the
# re-export as intentional instead of flagging it for removal (removing it would
# silently break every `ast_workflows._name` qualified test access).
from tensor_grep.cli.ast_workflow_rules import (
    _ast_run_remediation_lines as _ast_run_remediation_lines,
)
from tensor_grep.cli.ast_workflow_rules import (
    _build_ast_run_search_payload as _build_ast_run_search_payload,
)
from tensor_grep.cli.ast_workflow_rules import (
    _emit_ast_run_incomplete as _emit_ast_run_incomplete,
)
from tensor_grep.cli.ast_workflow_rules import (
    _extract_rule_member_patterns as _extract_rule_member_patterns,
)
from tensor_grep.cli.ast_workflow_rules import (
    _iter_yaml_files as _iter_yaml_files,
)

# EXPLICIT re-exports (`X as X`). cli/main.py imports these three THROUGH this facade,
# and mypy runs with implicit_reexport off, so a plain `from ... import X` here is a
# private binding as far as the type checker is concerned -- runtime resolves it fine
# and `mypy` fails with attr-defined. Caught by CI, not locally.
from tensor_grep.cli.ast_workflow_rules import (
    _load_ast_project_data as _load_ast_project_data,
)
from tensor_grep.cli.ast_workflow_rules import (
    _load_rule_specs_and_meta as _load_rule_specs_and_meta,
)
from tensor_grep.cli.ast_workflow_rules import (
    _load_test_data_and_meta as _load_test_data_and_meta,
)
from tensor_grep.cli.ast_workflow_rules import (
    _match_node_identity as _match_node_identity,
)
from tensor_grep.cli.ast_workflow_rules import (
    _pattern_is_native_shaped as _pattern_is_native_shaped,
)
from tensor_grep.cli.ast_workflow_rules import (
    _precompute_orchestration_hints as _precompute_orchestration_hints,
)
from tensor_grep.cli.ast_workflow_rules import (
    _rule_member_patterns as _rule_member_patterns,
)
from tensor_grep.cli.ast_workflow_rules import (
    _select_ast_backend_name_for_pattern as _select_ast_backend_name_for_pattern,
)
from tensor_grep.cli.ast_workflow_rules import (
    _select_ast_backend_name_for_rule as _select_ast_backend_name_for_rule,
)
from tensor_grep.cli.ast_workflow_rules import (
    ast_info_command as ast_info_command,
)
from tensor_grep.cli.ast_workflow_rules import (
    main_entry as main_entry,
)
from tensor_grep.cli.marked_text import disclose_unsearched_sources
from tensor_grep.cli.scan_guardrails import BroadScanRefusedError, ensure_scan_not_broad
from tensor_grep.cli.terminal_output import sanitize_terminal_controls

if TYPE_CHECKING:
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import MatchLine, SearchResult

# Global caches
_YAML_MODULE: Any = None
_YAML_LOADER: Any = None
_BACKEND_AVAILABILITY: dict[tuple[str, type[Any], str], bool] = {}
_SUPPORTED_NATIVE_PATTERN_RE = None
_CACHED_BACKENDS: dict[tuple[str, type[Any]], Any] = {}
_NORM_CACHE: dict[str, str] = {}


_AST_GREP_REMEDIATION = (
    " -- install the ast-grep CLI to enable it: `pip install tensor-grep[scan]` "
    "(or `pip install ast-grep-cli`, or `npm i -g @ast-grep/cli`). A bare "
    "`pip install tensor-grep` does not include it, so every built-in "
    "`tg scan --ruleset` fails until it is on PATH."
)


"""Remediation appended to EVERY ast-grep-unavailable refusal.

One constant, not a literal per site: a remediation present on one reachable path and absent
on another is the LOGGED-DEGRADE failure this repo has already paid for -- the user meets
whichever path their input takes.

`AstGrepWrapperBackend.is_available()` probes for an `ast-grep`/`sg` BINARY on PATH, so the
CLI distribution is what must be named; `ast-grep-py` ships Python bindings and would be
advice that does not fix the problem. Verified in a clean container on the PUBLISHED wheel:
`tg scan --ruleset subprocess-safe` exits 1, `pip install ast-grep-cli` puts `ast-grep` on
PATH, and the same command then exits 0 with `matched_rules: 1`.
"""


def _fast_norm(p: str) -> str:
    """Fast path normalization for string comparison on Windows."""
    if p not in _NORM_CACHE:
        # normpath + lower is usually enough for absolute paths we control
        _NORM_CACHE[p] = os.path.normpath(p).lower()
    return _NORM_CACHE[p]


def execute_rewrite_apply_json(*args: Any, **kwargs: Any) -> tuple[str, int]:
    """
    Lazy wrapper for execute_rewrite_apply_json to allow monkeypatching in tests
    without paying the import cost at module load time.
    """
    from tensor_grep.cli.mcp_server import execute_rewrite_apply_json as real_func

    return real_func(*args, **kwargs)


def execute_rewrite_plan_json(*args: Any, **kwargs: Any) -> tuple[str, int]:
    """
    Lazy wrapper for execute_rewrite_plan_json to allow monkeypatching in tests
    without paying the import cost at module load time.
    """
    from tensor_grep.cli.mcp_server import execute_rewrite_plan_json as real_func

    return real_func(*args, **kwargs)


def _get_yaml() -> tuple[Any, Any]:
    global _YAML_MODULE, _YAML_LOADER
    if _YAML_MODULE is None or _YAML_LOADER is None:
        import yaml

        _YAML_MODULE = yaml
        _YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    return _YAML_MODULE, _YAML_LOADER


def _reset_yaml_cache() -> None:
    global _YAML_MODULE, _YAML_LOADER
    _YAML_MODULE = None
    _YAML_LOADER = None


def _parse_yaml_dict_text(text: str, path: Path) -> dict[str, object]:
    import io

    yaml_mod, loader = _get_yaml()
    handle = io.StringIO(text)
    try:
        loaded = yaml_mod.load(handle, Loader=loader) or {}
    except yaml_mod.YAMLError:
        _reset_yaml_cache()
        yaml_mod, _loader = _get_yaml()
        handle.seek(0)
        try:
            loaded = yaml_mod.safe_load(handle) or {}
        except yaml_mod.YAMLError as exc:
            detail = str(exc).splitlines()[0] if str(exc).strip() else "parse error"
            raise ValueError(f"Invalid YAML in {path}: {detail}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"YAML in {path} must be a mapping.")
    return loaded


def _load_yaml_dict(path: Path) -> dict[str, object]:
    yaml_mod, loader = _get_yaml()
    with path.open(encoding="utf-8") as handle:
        try:
            loaded = yaml_mod.load(handle, Loader=loader) or {}
        except yaml_mod.YAMLError:
            _reset_yaml_cache()
            yaml_mod, _loader = _get_yaml()
            handle.seek(0)
            try:
                loaded = yaml_mod.safe_load(handle) or {}
            except yaml_mod.YAMLError as exc:
                detail = str(exc).splitlines()[0] if str(exc).strip() else "parse error"
                raise ValueError(f"Invalid YAML in {path}: {detail}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"YAML in {path} must be a mapping.")
    return loaded


def _normalize_string_list(value: object, fallback: list[str]) -> list[str]:
    if value is None:
        return fallback
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return fallback


def _get_cache_dir(root_dir: Path) -> Path:
    return root_dir / ".tg_cache" / "ast"


# M16 (F3) / C4 (F6): twin of PROJECT_DATA_V6_SCHEMA_VERSION in
# rust_core/src/backend_ast_workflow/mod.rs. Python is a compatibility READER of
# the Rust-written `project_data_v6.json` cache; v4 adds `rule_file_sha256` and
# `test_file_sha256` digests with exact mtime (`!=`) + content verification so
# older/same-mtime edits never serve stale caches. Bump BOTH constants together
# whenever the persisted cache schema changes.
_PROJECT_DATA_CACHE_SCHEMA_VERSION = 4


def _ast_search_backend_error(
    detail: str,
    pattern: str,
    path: str,
    *,
    json_mode: bool,
    backend_name: str | None = None,
) -> int:
    if json_mode:
        payload: dict[str, Any] = {
            "version": 1,
            "schema_version": 1,
            "mode": "search",
            "total_matches": 0,
            "ok": False,
            "error": "backend_error",
            "detail": detail,
        }
        if backend_name is not None:
            payload["routing_backend"] = backend_name
            payload["routing_reason"] = "ast"
        payload["query"] = pattern
        payload["path"] = path
        _safe_stdout_line(json.dumps(payload))
    else:
        print(f"Error: {detail}", file=sys.stderr)
    return 2


def lone_path_error(positionals: list[str], *, semantic_options: bool) -> str | None:
    """Without `--pattern`, a lone positional that exists is a PATH with no PATTERN, not a
    pattern to search for (which reads as "no matches")."""
    # os.path, not Path: before 3.13 Path.exists() raises for a very long name on Linux and macOS.
    if len(positionals) != 1 or not os.path.exists(positionals[0]):
        return None
    if semantic_options:
        return (
            "tg run ast-grep semantic options require --pattern <PATTERN> before PATH; "
            "positional arguments without --pattern are treated as PATTERN."
        )
    return (
        f"tg run requires a PATTERN. Received only a PATH ({positionals[0]!r}); pass the AST "
        "pattern before the path (tg run <PATTERN> <PATH>) or use --pattern <PATTERN>."
    )


def run_command(
    pattern: str,
    path: str | None = None,
    *,
    rewrite: str | None = None,
    lang: str | None = None,
    apply: bool = False,
    verify: bool = False,
    json_mode: bool = False,
    checkpoint: bool = False,
    audit_manifest: str | None = None,
    audit_signing_key: str | None = None,
    lint_cmd: str | None = None,
    test_cmd: str | None = None,
    policy: str | None = None,
    interactive: bool = False,
    filter_regex: str | None = None,
    files_with_matches: bool = False,
    selector: str | None = None,
    strictness: str | None = None,
    stdin: bool = False,
    globs: list[str] | None = None,
    verbose: bool = False,
) -> int:
    # M4: ``--batch-rewrite`` is handled entirely by the native Rust binary
    # (``rust_core/src/main.rs`` → ``parse_batch_rewrite_config_value``).
    # It is NOT routed through this Python function; bootstrap.py dispatches
    # ``tg run --batch-rewrite`` straight to ``_run_native_tg_command``.
    #
    # The ``--batch-rewrite`` config file format is:
    #
    #   {
    #     "rewrites": [
    #       {"pattern": "<ast-pattern>", "replacement": "<replacement>", "lang": "<language>"},
    #       ...
    #     ],
    #     "verify": false   // optional boolean, default false
    #   }
    #
    # Passing a JSON array (``[ ... ]``) instead of an object produces the error
    # "invalid batch rewrite config field `$`: expected object" from the Rust
    # parser (rust_core/src/main.rs:parse_batch_rewrite_config_value, line ~6088).
    # That error originates in Rust; see cross-file FLAG below for the fix location.
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.pipeline import ConfigurationError
    from tensor_grep.core.result import SearchResult, merge_runtime_routing

    if filter_regex is not None and (apply or rewrite is not None):
        print("--filter cannot be combined with rewrite or apply modes.", file=sys.stderr)
        return 1

    if verbose and (
        filter_regex is not None or interactive or selector or strictness or stdin or globs
    ):
        print(
            "--verbose is not supported with Python-passthrough tg run options.",
            file=sys.stderr,
        )
        return 1

    if policy is not None and (interactive or not apply):
        # --interactive applies one file at a time, which a policy's checks and rollback do not fit.
        print(
            "--policy requires --apply and cannot be combined with --interactive.", file=sys.stderr
        )
        return 1
    if (
        (verify or checkpoint or audit_manifest or audit_signing_key or lint_cmd or test_cmd)
        and not apply
        and not interactive
    ):
        print(
            "--verify, --checkpoint, --audit-manifest, --audit-signing-key, --lint-cmd, and "
            "--test-cmd require --apply or --interactive.",
            file=sys.stderr,
        )
        return 1
    if interactive and rewrite is None:
        print("--interactive requires --rewrite.", file=sys.stderr)
        return 1
    # The native manifest cannot name a checkpoint that Python creates, and a reader would take
    # its empty field to mean that none was made.
    if checkpoint and audit_manifest and policy is not None and sys.platform != "win32":
        print(
            "--audit-manifest cannot record a --checkpoint under --policy on Linux/macOS; "
            "leave one of the two out",
            file=sys.stderr,
        )
        return 2
    # A policy apply creates its checkpoint in Python, which works everywhere.
    if checkpoint and policy is None and sys.platform != "win32":
        from tensor_grep.cli.bootstrap_search_guards import resolve_native_or_exit

        # Native tg cannot create one here; without it, Python creates the checkpoint itself.
        if resolve_native_or_exit():
            print(
                "--checkpoint is not available on Linux/macOS; run `tg checkpoint create` first, "
                "then repeat without --checkpoint",
                file=sys.stderr,
            )
            return 2
    if interactive and (lint_cmd or test_cmd) and sys.platform != "win32":
        print(
            "--interactive with --lint-cmd/--test-cmd is unavailable on POSIX (no whole-process-"
            "tree containment); use `tg run --apply` with those options instead.",
            file=sys.stderr,
        )
        return 2
    semantic_run_options = bool(selector or strictness or stdin or globs)
    if semantic_run_options and (
        rewrite is not None
        or apply
        or verify
        or checkpoint
        or audit_manifest is not None
        or audit_signing_key is not None
        or lint_cmd is not None
        or test_cmd is not None
        or policy is not None
        or interactive
    ):
        print(
            "ast-grep semantic run options are read-only in tg run; use ast-grep directly "
            "for semantic rewrites.",
            file=sys.stderr,
        )
        return 1
    if stdin and files_with_matches:
        print("--stdin cannot be combined with --files-with-matches.", file=sys.stderr)
        return 1
    if stdin and path:
        print("--stdin cannot be combined with a PATH argument.", file=sys.stderr)
        return 1

    if files_with_matches and (
        rewrite is not None
        or apply
        or verify
        or checkpoint
        or audit_manifest is not None
        or audit_signing_key is not None
        or lint_cmd is not None
        or test_cmd is not None
        or policy is not None
        or interactive
        or json_mode
    ):
        print("--files-with-matches is a read-only text output mode.", file=sys.stderr)
        return 1

    # One language for preview, plan and apply. A read-only search infers it per file.
    assumed_python = False
    if not lang and rewrite is not None:
        lang, assumed_python = _run_language(None if stdin else path)
    note = assumed_python and not json_mode
    if note and path and os.path.isfile(path):
        print(_ASSUMED_PYTHON_NOTE, file=sys.stderr)
        note = False

    compiled_filter: re.Pattern[str] | None = None
    if filter_regex is not None:
        try:
            compiled_filter = re.compile(filter_regex)
        except re.error as exc:
            print(f"Invalid --filter regex: {exc}", file=sys.stderr)
            return 2

    if rewrite is not None and not apply and not interactive:
        rewrite_json, exit_code = execute_rewrite_plan_json(
            pattern=pattern,
            replacement=rewrite,
            lang=lang or "",
            path=path or ".",
        )
        if json_mode:
            _safe_stdout_line(_inject_run_json_fields(rewrite_json, "rewrite-plan"))
        else:
            from tensor_grep.cli.formatters.human_fmt import format_rewrite_plan_human

            _safe_stdout_line(format_rewrite_plan_human(rewrite_json))
            if reason := json.loads(rewrite_json).get("incomplete_reason"):
                print(sanitize_terminal_controls(reason), file=sys.stderr)
        if note and _found_no_edit(rewrite_json):
            print(_ASSUMED_PYTHON_NOTE, file=sys.stderr)
        return exit_code

    if (apply or interactive) and not filter_regex and not interactive:
        if rewrite is None:
            print(f"--{'apply' if apply else 'interactive'} requires --rewrite.", file=sys.stderr)
            return 1

        rewrite_json, exit_code = execute_rewrite_apply_json(
            pattern=pattern,
            replacement=rewrite,
            lang=lang or "",
            path=path or ".",
            verify=verify,
            checkpoint=checkpoint,
            audit_manifest=audit_manifest,
            audit_signing_key=audit_signing_key,
            lint_cmd=lint_cmd,
            test_cmd=test_cmd,
            policy=policy,
            # Trusted local CLI: a user who typed `tg run --apply --policy` is trusted
            # to run its lint_cmd/test_cmd (unlike the agent-steerable MCP surface).
            allow_validation_commands=True,
            trusted_local_cli=True,
        )
        _safe_stdout_line(_inject_run_json_fields(rewrite_json, "apply"))
        if note and _found_no_edit(rewrite_json):
            print(_ASSUMED_PYTHON_NOTE, file=sys.stderr)
        return exit_code

    search_path = path or "."
    if path is not None and not stdin and not Path(search_path).exists():
        return _ast_search_backend_error(
            f"AST input path not found: {search_path}", pattern, search_path, json_mode=json_mode
        )
    stdin_input = sys.stdin.read() if stdin else None
    cfg = SearchConfig(
        ast=True,
        ast_prefer_native=not semantic_run_options,
        lang=lang or ("python" if stdin else None),
        query_pattern=pattern,
        ast_selector=selector,
        ast_strictness=strictness,
        ast_stdin=stdin,
        ast_stdin_input=stdin_input,
        glob=list(globs or []),
        json_mode=json_mode,
    )
    try:
        backend = _select_ast_backend_for_pattern(cfg, pattern)
    except ConfigurationError as exc:
        # honest-error mirror of Task #166's main.py `_exit_search_error` pattern
        # (main.py's Pipeline-construction ConfigurationError handler). A `$`-metavariable
        # (wrapper-shaped) pattern requires the ast-grep `sg` binary; when neither the wrapper
        # nor a native-shaped fallback can serve it, _select_ast_backend_for_pattern
        # deliberately raises ConfigurationError (Backend Fail-Closed Contract) rather than
        # silently rerouting to native tree-sitter, which speaks a different query DSL and
        # would return wrong/empty results instead of an honest error (task #141 -- no
        # translation shim). This call previously sat outside any try/except, so the
        # ConfigurationError propagated as a raw, uncaught Python traceback; catch it here and
        # surface a clean, actionable message + exit 2 instead, like every other expected
        # run_command error path. Only this specific, deliberate exception type is caught -- a
        # genuinely unexpected exception still surfaces loudly.
        message = (
            f"{exc} This pattern needs a metavariable-capable ast-grep matcher: install the "
            "ast-grep `sg` binary (https://ast-grep.github.io/guide/quick-start.html) so "
            "$NAME/$$$ARGS patterns can run, or rewrite the pattern without $ metavariables "
            "to use tg's native fallback."
        )
        if json_mode:
            _safe_stdout_line(
                json.dumps({
                    "version": 1,
                    "schema_version": 1,
                    "mode": "search",
                    "total_matches": 0,
                    "ok": False,
                    "error": "configuration_error",
                    "detail": str(exc),
                    "query": pattern,
                    "path": search_path,
                })
            )
        else:
            print(f"Error: {message}", file=sys.stderr)
        return 2
    backend_name = type(backend).__name__

    if not json_mode and not files_with_matches:
        _safe_stdout_line(f"Executing {_describe_ast_backend_mode(backend_name)} run...")

        if backend_name not in {"AstBackend", "AstGrepWrapperBackend"}:
            print(
                "Warning: AstBackend not available (requires tree-sitter or ast-grep). "
                "Falling back to CPU regex.",
                file=sys.stderr,
            )

    all_results = SearchResult(matches=[], total_files=0, total_matches=0)
    candidate_files: list[str] | None = None

    try:
        if backend_name == "AstGrepWrapperBackend" and hasattr(backend, "search_many"):
            search_paths = [] if stdin else [search_path]
            cast(Any, backend).collect_scan = True
            result = cast(Any, backend).search_many(search_paths, pattern, config=cfg)
            all_results.matches.extend(result.matches)
            all_results.matched_file_paths.extend(result.matched_file_paths)
            all_results.total_matches += result.total_matches
            all_results.total_files = max(all_results.total_files, result.total_files)
            merge_runtime_routing(all_results, result)
        else:
            from tensor_grep.io.directory_scanner import (
                DirectoryScanner,
                format_scanner_incompleteness,
            )

            scanner = DirectoryScanner(cfg)
            candidate_files, _, _ = _collect_candidate_files(scanner, [search_path])
            disclosure = format_scanner_incompleteness(scanner, strict_attributes=False)
            if disclosure is not None:
                all_results.incomplete_reason_class, all_results.incomplete_reason = disclosure
                all_results.result_incomplete = True
            for current_file in candidate_files:
                result = backend.search(current_file, pattern, config=cfg)
                all_results.matches.extend(result.matches)
                all_results.matched_file_paths.extend(result.matched_file_paths)
                all_results.total_matches += result.total_matches
                if result.total_files > 0 or result.total_matches > 0:
                    all_results.total_files += 1
                merge_runtime_routing(all_results, result)
        if (
            backend_name == "AstGrepWrapperBackend"
            and all_results.total_matches == 0
            and hasattr(backend, "pattern_warning")
        ):
            if warning := backend.pattern_warning(pattern, cfg):
                raise BackendExecutionError(f"Malformed AST pattern: {warning}")
    except BackendExecutionError as exc:
        # audit M2: --selector/--strictness combinations ast-grep rejects must surface as a
        # structured error (or a clean stderr message), never a raw Python traceback.
        return _ast_search_backend_error(
            str(exc), pattern, search_path, json_mode=json_mode, backend_name=backend_name
        )

    missed = disclose_unsearched_sources(all_results, backend, [search_path], candidate_files, cfg)

    # Filter matches
    if compiled_filter is not None:
        all_results.matches = [m for m in all_results.matches if compiled_filter.search(m.text)]
        all_results.total_matches = len(all_results.matches)
        all_results.matched_file_paths = list(
            dict.fromkeys(match.file for match in all_results.matches if match.file)
        )
        all_results.total_files = len(all_results.matched_file_paths)

    if note and not all_results.matches:
        print(_ASSUMED_PYTHON_NOTE, file=sys.stderr)

    if interactive and rewrite is not None:
        # Perform interactive rewrites
        if all_results.result_incomplete:
            _emit_ast_run_incomplete(all_results.incomplete_reason)
            if not missed:  # files no engine can read do not stop the edit of the others
                return 2
        done = 2 if missed else 0
        if not all_results.matches:
            print("No matches found to rewrite.", file=sys.stderr)
            return done

        # Group matches by file for more natural interactive flow
        matches_by_file: dict[str, list[MatchLine]] = {}
        for match in all_results.matches:
            matches_by_file.setdefault(match.file, []).append(match)

        if audit_manifest and len(matches_by_file) > 1:
            print(
                "--interactive with --audit-manifest requires matches from exactly one file.",
                file=sys.stderr,
            )
            return 2

        applied_files: set[str] = set()
        for file_path, file_matches in matches_by_file.items():
            _safe_stdout_line(f"{chr(10)}File: {file_path}")

            for m in file_matches:
                _safe_stdout_line(f"  L{m.line_number}: {m.text.strip()}")

            try:
                choice = (
                    input(f"Apply rewrite to {len(file_matches)} matches in this file? [y/n/a/q]: ")
                    .strip()
                    .lower()
                )
            except (EOFError, RuntimeError):  # closed input too; never "": that means yes
                print("\nInput ended: nothing was applied.", file=sys.stderr)
                return 2
            if choice == "q":
                break
            if choice == "a":
                # Apply all remaining files
                keys = list(matches_by_file.keys())
                for remaining_file in keys[keys.index(file_path) :]:
                    applied_files.add(remaining_file)
                break

            if choice in ("y", "yes", ""):
                applied_files.add(file_path)

        if not applied_files:
            print("No changes applied.")
            return done

        total_applied = 0
        failed = 0
        for f in applied_files:
            rewrite_json, exit_code = execute_rewrite_apply_json(
                pattern=pattern,
                replacement=rewrite,
                lang=lang or "",
                path=f,
                verify=verify,
                checkpoint=checkpoint,
                audit_manifest=audit_manifest,
                audit_signing_key=audit_signing_key,
                lint_cmd=lint_cmd,
                test_cmd=test_cmd,
                # Trusted local CLI (interactive apply): user-invoked, so validation
                # commands are permitted here — the MCP boundary is gated separately.
                allow_validation_commands=True,
                trusted_local_cli=True,
            )
            if exit_code != 0:
                failed += 1
                print(f"Error applying rewrite to {f}: {rewrite_json}", file=sys.stderr)
                continue
            total_applied += 1

        if failed:
            print(
                f"Rewrite apply failed for {failed} of {len(applied_files)} files; "
                f"{total_applied} succeeded; failed files may already have been modified; "
                "check them before retrying.",
                file=sys.stderr,
            )
            return 1
        print(f"Successfully applied rewrites to {total_applied} files.")
        return done

    return _emit_ast_run_search_results(
        json_mode=json_mode,
        files_with_matches=files_with_matches,
        stdin=stdin,
        stdin_input=stdin_input,
        backend_name=backend_name,
        pattern=pattern,
        search_path=search_path,
        result=all_results,
        lang=lang,
        selector=selector,
        cfg=cfg,
        candidate_files=candidate_files,
    )


def _get_cached_backend(name: str) -> Any:
    backend_class: type[Any]
    if name == "AstBackend":
        from tensor_grep.backends.ast_backend import AstBackend

        backend_class = AstBackend
    elif name == "AstGrepWrapperBackend":
        from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend

        backend_class = AstGrepWrapperBackend
    else:
        raise ValueError(f"Unknown AST backend: {name}")

    cache_key = (name, backend_class)
    if cache_key not in _CACHED_BACKENDS:
        _CACHED_BACKENDS[cache_key] = backend_class()
    return _CACHED_BACKENDS[cache_key]


def _check_backend_available(name: str) -> bool:
    """Check if a backend is available with class-aware caching to support monkeypatching."""
    backend = _get_cached_backend(name)
    backend_class = type(backend)
    cache_key = (name, backend_class, "availability")
    if cache_key not in _BACKEND_AVAILABILITY:
        _BACKEND_AVAILABILITY[cache_key] = backend.is_available()
    return _BACKEND_AVAILABILITY[cache_key]


def _select_ast_backend_for_pattern(
    base_config: SearchConfig,
    pattern: str,
    backend_cache: dict[tuple[str | None, str, bool, bool], Any] | None = None,
) -> Any:
    global _SUPPORTED_NATIVE_PATTERN_RE, _BACKEND_AVAILABILITY, _CACHED_BACKENDS

    from dataclasses import replace

    if _SUPPORTED_NATIVE_PATTERN_RE is None:
        _SUPPORTED_NATIVE_PATTERN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

    stripped_pattern = pattern.strip()
    supports_native_pattern = bool(
        stripped_pattern
        and (
            stripped_pattern.startswith("(")
            or _SUPPORTED_NATIVE_PATTERN_RE.fullmatch(stripped_pattern)
        )
    )
    requires_ast_grep_wrapper = bool(
        base_config.ast_selector
        or base_config.ast_strictness
        or base_config.ast_stdin
        or base_config.glob
    )
    pattern_kind = (
        "native"
        if (
            base_config.ast_prefer_native
            and not requires_ast_grep_wrapper
            and supports_native_pattern
            and is_native_ast_language(base_config.lang)
        )
        else "wrapper"
    )
    cache_key = (
        base_config.lang,
        pattern_kind,
        base_config.ast_prefer_native,
        requires_ast_grep_wrapper,
    )
    if backend_cache is not None and cache_key in backend_cache:
        return backend_cache[cache_key]

    from tensor_grep.core.pipeline import Pipeline

    backend: Any
    if Pipeline.__module__ == "tensor_grep.core.pipeline":
        # Prefer the ast-grep wrapper whenever it is available -- it is the stable,
        # results-defining backend for BOTH native-shaped and wrapper-shaped patterns.
        # The native tree-sitter AstBackend uses a DIFFERENT query DSL and returns
        # DIFFERENT results for the same pattern (e.g. `identifier`: native matches every
        # identifier node, the wrapper's code-pattern matches none), so it must NOT be
        # silently preferred here -- that would change `tg run`/`tg scan` results for every
        # box that has ast-grep + tree-sitter but no CUDA. Making native the CPU-perf default
        # (and reconciling the two DSLs) is tracked separately (task #141). Native is reached
        # ONLY as the ast-grep-absent fallback for native-shaped patterns.
        if _check_backend_available("AstGrepWrapperBackend"):
            backend = _get_cached_backend("AstGrepWrapperBackend")
        elif pattern_kind == "native" and _check_backend_available("AstBackend"):
            backend = _get_cached_backend("AstBackend")
        elif pattern_kind == "wrapper":
            from tensor_grep.core.pipeline import ConfigurationError

            raise ConfigurationError(
                "Explicit AST search requires AST dependencies: ast-grep wrapper backend "
                "is required for this pattern but is not available" + _AST_GREP_REMEDIATION
            )
        else:
            backend = Pipeline(config=replace(base_config, query_pattern=pattern)).get_backend()
    else:
        backend = Pipeline(config=replace(base_config, query_pattern=pattern)).get_backend()

    if backend_cache is not None:
        backend_cache[cache_key] = backend
    return backend


def _select_ast_backend_for_rule(
    base_config: SearchConfig,
    rule: Mapping[str, object],
    backend_cache: dict[tuple[str | None, str, bool, bool], Any] | None = None,
) -> Any:
    """Composite-aware backend selection (M16 F3): a rule's backend must serve
    EVERY member. A composite with any non-native-shaped member routes to the
    ast-grep wrapper, and FAILS CLOSED (ConfigurationError) when the wrapper is
    unavailable — never routed through a backend that only serves the first
    member. All-native composites and single-pattern rules delegate to the
    single-pattern selection on the first member.
    """
    if _rule_needs_ast_grep_wrapper(rule):
        if _check_backend_available("AstGrepWrapperBackend"):
            return _get_cached_backend("AstGrepWrapperBackend")
        from tensor_grep.core.pipeline import ConfigurationError

        raise ConfigurationError(
            "Explicit AST search requires AST dependencies: ast-grep wrapper "
            "backend is required for composite rule members but is not available"
            + _AST_GREP_REMEDIATION
        )
    return _select_ast_backend_for_pattern(
        base_config, _rule_member_patterns(rule)[0], backend_cache
    )


def scan_command(
    config: str | None = "sgconfig.yml",
    ruleset: str | None = None,
    inline_rules: str | None = None,
    path: str | None = None,
    apply: bool = False,
    json_mode: bool = False,
    checkpoint: bool = False,
    audit_manifest: str | None = None,
    audit_signing_key: str | None = None,
    lint_cmd: str | None = None,
    test_cmd: str | None = None,
    policy: str | None = None,
    optimize_context: bool = False,
    render_profile: str = "compact",
    max_tokens: int | None = None,
    include_evidence: bool = False,
    max_evidence_snippets_per_file: int = 1,
    max_evidence_snippet_chars: int = 120,
    glob: list[str] | None = None,
    file_type: list[str] | None = None,
    max_depth: int | None = None,
    allow_broad_generated_scan: bool = False,
) -> int:
    from dataclasses import replace

    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import SearchResult, merge_runtime_routing

    scanner_incompleteness: tuple[str, str] | None = None
    if inline_rules:
        from tensor_grep.cli import ast_scan

        try:
            rules = ast_scan._load_inline_rule_specs(inline_rules)
            if not rules:
                print("Error: No valid rules found in inline rules.", file=sys.stderr)
                return 1
            root_dir = Path(path or ".").resolve()
            ensure_scan_not_broad(
                [str(root_dir)],
                globs=list(glob or []),
                file_types=list(file_type or []),
                max_depth=max_depth,
                allow_broad_generated_scan=allow_broad_generated_scan,
            )
            project_cfg = {
                "language": normalize_ast_language(rules[0].get("language", "python")),
                "root_dir": root_dir,
            }
            hints: dict[str, Any] = {}
            from tensor_grep.io.directory_scanner import (
                DirectoryScanner,
                format_scanner_incompleteness,
            )

            cfg = SearchConfig(
                ast=True,
                ast_prefer_native=True,
                lang=cast(str, project_cfg["language"]),
                glob=list(glob or []) or None,
                file_type=list(file_type or []) or None,
                max_depth=max_depth,
            )
            scanner = DirectoryScanner(cfg)
            candidate_files, _, _ = _collect_candidate_files(
                scanner, [str(project_cfg["root_dir"])]
            )
            scanner_incompleteness = format_scanner_incompleteness(scanner, strict_attributes=False)
            if not json_mode:
                print("Scanning project using inline rules...")
        except BroadScanRefusedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except (AttributeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    elif ruleset:
        from tensor_grep.cli.rule_packs import resolve_rule_pack

        try:
            ruleset_meta, rules = resolve_rule_pack(ruleset, None)
            root_dir = Path(path or ".").resolve()
            ensure_scan_not_broad(
                [str(root_dir)],
                globs=list(glob or []),
                file_types=list(file_type or []),
                max_depth=max_depth,
                allow_broad_generated_scan=allow_broad_generated_scan,
            )
            project_cfg = {
                "config_path": f"builtin:{ruleset_meta['name']}",
                "root_dir": root_dir,
                "rule_dirs": [],
                "test_dirs": [],
                "language": ruleset_meta["language"],
            }
            hints = {}
            from tensor_grep.io.directory_scanner import (
                DirectoryScanner,
                format_scanner_incompleteness,
            )

            cfg = SearchConfig(
                ast=True,
                ast_prefer_native=True,
                lang=cast(str, project_cfg["language"]),
                glob=list(glob or []) or None,
                file_type=list(file_type or []) or None,
                max_depth=max_depth,
            )
            scanner = DirectoryScanner(cfg)
            candidate_files, _, _ = _collect_candidate_files(
                scanner, [str(project_cfg["root_dir"])]
            )
            scanner_incompleteness = format_scanner_incompleteness(scanner, strict_attributes=False)
            if not json_mode:
                print(
                    f"Scanning project using built-in ruleset {ruleset_meta['name']} ({ruleset_meta['language']})..."
                )
        except BroadScanRefusedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    else:
        try:
            project_cfg, rules, candidate_files, _, hints = _load_ast_project_data(config)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        scanner_incompleteness = cast(
            tuple[str, str] | None, project_cfg.get("scanner_incompleteness")
        )
        if not json_mode:
            print(
                f"Scanning project using adaptive AST routing based on {project_cfg.get('config_path', config or 'sgconfig.yml')}..."
            )

    if not rules:
        print("Error: No valid rules found in configured rule directories.", file=sys.stderr)
        return 1

    cfg = SearchConfig(
        ast=True,
        ast_prefer_native=True,
        lang=cast(str, project_cfg["language"]),
        glob=list(glob or []) or None,
        file_type=list(file_type or []) or None,
        max_depth=max_depth,
    )
    root_dir = cast(Path, project_cfg["root_dir"])
    backend_names_used: set[str] = set()
    scan_result = SearchResult(matches=[], total_files=0, total_matches=0)
    if scanner_incompleteness is not None:
        scan_result.incomplete_reason_class, scan_result.incomplete_reason = scanner_incompleteness
        scan_result.result_incomplete = True
    backend_hints = hints.get("backend_hints", {})

    wrapper_rules: list[dict[str, Any]] = []
    other_resolved: list[tuple[dict[str, Any], SearchConfig, Any]] = []

    for rule in rules:
        rule_cfg = cfg if rule["language"] == cfg.lang else replace(cfg, lang=rule["language"])
        backend_name = backend_hints.get(rule["id"])
        if backend_name and _check_backend_available(backend_name):
            backend = _get_cached_backend(backend_name)
        else:
            # M16 F3: rule-aware fallback — a composite with non-native members
            # must reach a backend that serves ALL members (or fail closed).
            backend = _select_ast_backend_for_rule(rule_cfg, rule)

        if type(backend).__name__ == "AstGrepWrapperBackend" and hasattr(backend, "search_project"):
            wrapper_rules.append(rule)
        else:
            other_resolved.append((rule, rule_cfg, backend))

    wrapper_project_results: dict[str, SearchResult] | None = None
    if wrapper_rules:
        wrapper_backend = _get_cached_backend("AstGrepWrapperBackend")
        backend_names_used.add("AstGrepWrapperBackend")
        if not ruleset and not inline_rules:
            try:
                wrapper_project_results = wrapper_backend.search_project(
                    str(root_dir), str(project_cfg.get("config_path", config or ""))
                )
                project_aggregate = getattr(wrapper_project_results, "aggregate", None)
                if isinstance(project_aggregate, SearchResult):
                    merge_runtime_routing(scan_result, project_aggregate)
            except Exception:
                wrapper_project_results = None
        if wrapper_project_results is None:
            for rule in wrapper_rules:
                rule_cfg = (
                    cfg if rule["language"] == cfg.lang else replace(cfg, lang=rule["language"])
                )
                other_resolved.append((rule, rule_cfg, wrapper_backend))

    total_matches = 0
    matched_rules = 0
    findings = []
    import hashlib

    # Process wrapper results
    for rule in wrapper_rules:
        if wrapper_project_results is not None:
            result = wrapper_project_results.get(
                rule["id"], SearchResult(matches=[], total_files=0, total_matches=0)
            )
            merge_runtime_routing(scan_result, result)
            rule_matches = result.total_matches
            total_matches += rule_matches
            if rule_matches > 0:
                matched_rules += 1

            matched_count = len(result.matched_file_paths)
            if matched_count == 0 and result.total_files > 0:
                matched_count = len({match.file for match in result.matches if match.file})

            if not json_mode:
                print(
                    f"[scan] rule={rule['id']} lang={rule['language']} "
                    f"matches={rule_matches} files={matched_count}"
                )

            files_list = list(result.matched_file_paths)
            if not files_list and result.total_files > 0:
                files_list = list({match.file for match in result.matches if match.file})

            fingerprint = hashlib.sha256(
                json.dumps(
                    {
                        "rule_id": rule["id"],
                        "language": rule["language"],
                        "files": sorted(files_list),
                    },
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()

            ev_data: dict[str, list[dict[str, Any]]] = {}
            for m in result.matches:
                if m.file:
                    ev_data.setdefault(m.file, []).append({
                        "line_number": m.line_number,
                        "text": m.text[:max_evidence_snippet_chars],
                    })

            evidence = []
            if ev_data:
                for f, snips in ev_data.items():
                    item: dict[str, Any] = {"file": f, "match_count": len(snips)}
                    if include_evidence:
                        item["snippets"] = snips[:max_evidence_snippets_per_file]
                    evidence.append(item)
            elif files_list and result.total_matches > 0:
                if len(files_list) == 1:
                    item = {"file": files_list[0], "match_count": result.total_matches}
                    if include_evidence:
                        item["snippets"] = []  # best effort
                    evidence.append(item)
                else:
                    for f in files_list:
                        item = {"file": f, "match_count": 1}
                        if include_evidence:
                            item["snippets"] = []
                        evidence.append(item)

            findings.append({
                "rule_id": rule["id"],
                "language": rule["language"],
                "severity": rule.get("severity", "warning"),
                "message": rule.get("message", ""),
                "matches": rule_matches,
                "files": files_list,
                "fingerprint": fingerprint,
                "evidence": evidence,
            })

    # Process other results (native or individual wrapper)
    for rule, rule_cfg, backend in other_resolved:
        backend_names_used.add(type(backend).__name__)
        matched_files: set[str] = set()

        # M16 F1: composite (multi-pattern any-of) rules scan EVERY member and
        # count each matched AST NODE once across members, deduplicating by
        # node SPAN via `_match_node_identity` (file, start_byte, end_byte; the
        # same key the Rust scan core unions) — two distinct nodes on one line
        # each count, matching whole-config ast-grep's per-node `any` count.
        # Single-pattern rules keep the legacy per-node total accounting.
        member_patterns = _rule_member_patterns(rule)
        composite = len(member_patterns) > 1
        seen_identities: set[tuple[str, int, int]] = set()
        rule_matches = 0
        composite_ev_data: dict[str, list[dict[str, Any]]] = {}
        use_wrapper_many = type(backend).__name__ == "AstGrepWrapperBackend" and hasattr(
            backend, "search_many"
        )

        for member_pattern in member_patterns:
            if use_wrapper_many:
                try:
                    result = cast(Any, backend).search_many(
                        [str(root_dir)], member_pattern, config=rule_cfg
                    )
                    merge_runtime_routing(scan_result, result)
                except RuntimeError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 1
                if not composite:
                    rule_matches += result.total_matches
                matched_files.update(result.matched_file_paths)
                if not matched_files and result.total_files > 0:
                    matched_files.update(match.file for match in result.matches if match.file)
                for m in result.matches:
                    if not m.file:
                        continue
                    if composite:
                        identity = _match_node_identity(m)
                        if identity in seen_identities:
                            continue
                        seen_identities.add(identity)
                    composite_ev_data.setdefault(m.file, []).append({
                        "line_number": m.line_number,
                        "text": m.text[:max_evidence_snippet_chars],
                    })
            else:
                for current_file in candidate_files:
                    try:
                        result = backend.search(current_file, member_pattern, config=rule_cfg)
                        merge_runtime_routing(scan_result, result)
                    except RuntimeError as exc:
                        print(f"Error: {exc}", file=sys.stderr)
                        return 1
                    if not composite:
                        rule_matches += result.total_matches
                    if result.total_files > 0 or result.total_matches > 0:
                        matched_files.add(current_file)
                    for m in result.matches:
                        ev_file = m.file or current_file
                        if composite:
                            identity = _match_node_identity(m, fallback_file=current_file)
                            if identity in seen_identities:
                                continue
                            seen_identities.add(identity)
                        if ev_file:
                            composite_ev_data.setdefault(ev_file, []).append({
                                "line_number": m.line_number,
                                "text": m.text[:max_evidence_snippet_chars],
                            })

        if composite:
            rule_matches = len(seen_identities)

        total_matches += rule_matches
        if rule_matches > 0:
            matched_rules += 1
        if not json_mode:
            print(
                f"[scan] rule={rule['id']} lang={rule['language']} "
                f"matches={rule_matches} files={len(matched_files)}"
            )

        files_list = list(matched_files)
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "rule_id": rule["id"],
                    "language": rule["language"],
                    "files": sorted(files_list),
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        evidence = []
        if composite_ev_data:
            for f, snips in composite_ev_data.items():
                item = {"file": f, "match_count": len(snips)}
                if include_evidence:
                    item["snippets"] = snips[:max_evidence_snippets_per_file]
                evidence.append(item)
        elif files_list and rule_matches > 0:
            if len(files_list) == 1:
                item = {"file": files_list[0], "match_count": rule_matches}
                if include_evidence:
                    item["snippets"] = []
                evidence.append(item)
            else:
                for f in files_list:
                    item = {"file": f, "match_count": 1}
                    if include_evidence:
                        item["snippets"] = []
                    evidence.append(item)

        findings.append({
            "rule_id": rule["id"],
            "language": rule["language"],
            "severity": rule.get("severity", "warning"),
            "message": rule.get("message", ""),
            "matches": rule_matches,
            "files": files_list,
            "fingerprint": fingerprint,
            "evidence": evidence,
        })

    if json_mode:
        payload: dict[str, Any] = {
            "version": 1,
            "schema_version": 1,
            "routing_backend": next(iter(backend_names_used))
            if backend_names_used
            else "AstGrepWrapperBackend",
            "routing_reason": "builtin-ruleset-scan"
            if ruleset
            else "inline-rules-scan"
            if inline_rules
            else "project-scan",
            "sidecar_used": False,
            "total_matches": total_matches,
            "matched_rules": matched_rules,
            "rule_count": len(rules),
            "backends": sorted(backend_names_used),
            "findings": findings,
        }
        if ruleset:
            payload["ruleset"] = ruleset
        _stamp_ast_scan_incompleteness(payload, scan_result)

        _safe_stdout_line(json.dumps(payload))
        return 0

    if scan_result.result_incomplete:
        _stamp: dict[str, Any] = {}
        _stamp_ast_scan_incompleteness(_stamp, scan_result)
        print(f"warning: INCOMPLETE SCAN: {_stamp['remediation']}")
    print(
        "Scan completed. "
        f"rules={len(rules)} matched_rules={matched_rules} total_matches={total_matches} "
        f"backends={','.join(sorted(backend_names_used)) or 'none'}"
    )
    return 0


def test_command(config: str | None = "sgconfig.yml", *, json_output: bool = False) -> int:
    from dataclasses import replace

    from tensor_grep.cli import prepare_format as _pf
    from tensor_grep.core.config import SearchConfig

    try:
        project_cfg, rules, _, test_data, _hints = _load_ast_project_data(config)
    except (FileNotFoundError, ValueError) as exc:
        return _pf.emit_test_json_error(str(exc), config, json_output=json_output)

    rules_by_id = _load_test_rule_index(project_cfg, rules)
    if rules_by_id is None:
        return _pf.emit_test_json_error(
            "Failed to load AST test rules.", config, json_output=json_output, quiet=True
        )

    cfg = SearchConfig(ast=True, ast_prefer_native=True, lang=cast(str, project_cfg["language"]))
    backend_names_used: set[str] = set()
    rule_case_groups: dict[tuple[int, tuple[str, ...], str], dict[str, Any]] = {}
    backend_cache: dict[tuple[str | None, str, bool, bool], Any] = {}

    total_cases = 0
    failures: list[str] = []
    snippet_cache: dict[tuple[str, str], str] = {}

    with TemporaryDirectory(
        prefix=".tg_test_session_", dir=project_cfg["root_dir"]
    ) as session_temp:
        # Resolve once for the session
        session_temp_path = Path(session_temp).resolve()

        for test_file_entry in test_data:
            test_file = test_file_entry["file"]
            cases = test_file_entry["cases"]

            for case in cases:
                case_id = str(case.get("id") or test_file_entry["stem"])
                linked_rule = case.get("ruleId")
                member_patterns = _extract_rule_member_patterns(case)
                try:
                    _reject_constrained_rule(case, case_id)
                    language = normalize_ast_language(case.get("language") or cfg.lang or "python")
                    raw_case_pattern = case.get("pattern")
                    has_explicit_pattern = raw_case_pattern is not None and raw_case_pattern != ""
                    if not member_patterns and (
                        has_explicit_pattern
                        or case.get("rule") is not None
                        or case.get("constraints") is not None
                    ):
                        failures.append(
                            f"{test_file}:{case_id}: unsupported or invalid inline rule/pattern"
                        )
                        continue
                    if (
                        not member_patterns
                        and isinstance(linked_rule, str)
                        and linked_rule in rules_by_id
                    ):
                        linked_spec = rules_by_id[linked_rule]
                        raw_members = _rule_member_patterns(linked_spec)
                        if all(p.strip() for p in raw_members):
                            member_patterns = raw_members
                        language = normalize_ast_language(
                            case.get("language") or linked_spec["language"]
                        )
                except ValueError as exc:
                    failures.append(f"{test_file}:{case_id}: {exc}")
                    continue
                if not member_patterns:
                    _append_test_pattern_failure(
                        linked_rule, rules_by_id, test_file, case_id, failures
                    )
                    continue
                valid_snippets = _normalize_string_list(case.get("valid"), [])
                invalid_snippets = _normalize_string_list(case.get("invalid"), [])
                if not valid_snippets and not invalid_snippets:
                    failures.append(f"{test_file}:{case_id}: empty valid/invalid test lists")
                    continue

                total_cases += len(valid_snippets) + len(invalid_snippets)
                case_cfg = cfg if language == cfg.lang else replace(cfg, lang=language)
                # Use orchestration hint if available
                rule_payload: dict[str, object] = {
                    "pattern": member_patterns[0],
                    "patterns": member_patterns,
                }
                backend = _select_ast_backend_for_rule(
                    case_cfg, rule_payload, backend_cache=backend_cache
                )

                backend_names_used.add(type(backend).__name__)

                # Unified batching for all backends that support search_many
                if hasattr(backend, "search_many"):
                    patterns_key = tuple(member_patterns)
                    batch_key = (id(backend), patterns_key, language)
                    batch = rule_case_groups.setdefault(
                        batch_key,
                        {
                            "backend": backend,
                            "case_cfg": case_cfg,
                            "patterns": patterns_key,
                            "language": language,
                            "items": [],
                        },
                    )
                    items = cast("list[tuple[str, str, bool]]", batch["items"])
                    case_key = f"{test_file}:{case_id}"
                    items.extend((case_key, snippet, False) for snippet in valid_snippets)
                    items.extend((case_key, snippet, True) for snippet in invalid_snippets)
                else:
                    # Fallback for backends without search_many
                    try:
                        suffix = _suffix_for_language(language)
                        for expected_match, snippets in (
                            (False, valid_snippets),
                            (True, invalid_snippets),
                        ):
                            for snippet in snippets:
                                cache_key = (snippet, language)
                                if cache_key in snippet_cache:
                                    temp_name_str = snippet_cache[cache_key]
                                else:
                                    temp_name = session_temp_path / f"snip_{uuid4().hex}{suffix}"
                                    temp_name.write_text(snippet, encoding="utf-8")
                                    temp_name_str = str(temp_name)
                                    snippet_cache[cache_key] = temp_name_str

                                has_match = False
                                for member_pattern in member_patterns:
                                    result = backend.search(
                                        temp_name_str, member_pattern, config=case_cfg
                                    )
                                    if (
                                        result.total_files > 0
                                        or result.total_matches > 0
                                        or result.matched_file_paths
                                    ):
                                        has_match = True
                                        break
                                if has_match != expected_match:
                                    failures.append(
                                        f"{test_file}:{case_id}: expected {'match' if expected_match else 'no match'}, got {'match' if has_match else 'no match'} for snippet {snippet!r}"
                                    )
                    except Exception as exc:
                        failures.append(f"{test_file}:{case_id}: backend error: {exc}")

        # Execute all batched tests
        if rule_case_groups:
            for batch in rule_case_groups.values():
                items = cast("list[tuple[str, str, bool]]", batch["items"])
                try:
                    batch_patterns = cast("tuple[str, ...]", batch["patterns"])
                    snippets = [snippet for _, snippet, _ in items]
                    combined = [False] * len(items)
                    for member_pattern in batch_patterns:
                        member_results = _batch_search_snippets(
                            batch["backend"],
                            temp_dir_path=session_temp_path,
                            case_cfg=cast("SearchConfig", batch["case_cfg"]),
                            pattern=member_pattern,
                            language=cast(str, batch["language"]),
                            snippets=snippets,
                            snippet_cache=snippet_cache,
                        )
                        combined = [a or b for a, b in zip(combined, member_results, strict=True)]

                    for (case_key, snippet, expected_match), has_match in zip(
                        items, combined, strict=True
                    ):
                        if has_match != expected_match:
                            failures.append(
                                f"{case_key}: expected {'match' if expected_match else 'no match'}, got "
                                f"{'match' if has_match else 'no match'} for snippet {snippet!r}"
                            )
                except Exception as exc:
                    for case_key, _, _ in items:
                        failures.append(f"{case_key}: backend error: {exc}")

    return _pf.emit_test_json_result(
        str(project_cfg["config_path"]),
        sorted(backend_names_used),
        total_cases,
        failures,
        json_output=json_output,
        backend_desc=_describe_ast_backend_modes(backend_names_used),
    )
