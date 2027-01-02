"""`tg sql`: read-only SQL over the AST symbol inventory in an in-memory SQLite sandbox.

Lives outside ``main.py`` (file-size ratchet); registered there as a thin command. The scan
completeness helpers are imported from ``main`` at call time (``main`` imports this module).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Literal, NoReturn

import typer

from tensor_grep.cli.docs_coverage import _SOURCE_SUFFIXES as _DOCS_SOURCE_SUFFIXES
from tensor_grep.cli.inventory import _CODE_SUFFIXES as _INVENTORY_CODE_SUFFIXES
from tensor_grep.cli.output_envelope import _validate_deadline_option
from tensor_grep.cli.repo_map_coverage_gaps import (
    LOSSY_DECODE_REASON,
    missing_parser_gaps,
    python_syntax_error_gap,
    source_coverage_gaps,
)

# Suffixes of files that can carry imports. A file with no registered language spec counts as
# an undetermined import set ONLY when it is one of these; docs, config, data and binaries have
# no imports at all. Union of the repo's existing code-suffix sets plus common scripting and
# functional languages neither lists (Sol audit on PR #1178: .sh and .rb were missing).
_IMPORT_BEARING_SUFFIXES = (
    _INVENTORY_CODE_SUFFIXES
    | _DOCS_SOURCE_SUFFIXES
    | frozenset({
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".rb",
        ".pl",
        ".pm",
        ".r",
        ".jl",
        ".dart",
        ".ex",
        ".exs",
        ".erl",
        ".hs",
        ".ml",
        ".clj",
        ".groovy",
        ".zig",
        ".nim",
        ".elm",
        ".fs",
        ".vb",
        ".sql",
        ".proto",
    })
)

# Mirrors main._DEFAULT_AGENT_REPO_SCAN_LIMIT (asserted equal in the unit tests).
_DEFAULT_AGENT_REPO_SCAN_LIMIT = 2000


_SAFE_SQL_FUNCTIONS = {
    "count",
    "upper",
    "lower",
    "substr",
    "substring",
    "length",
    "min",
    "max",
    "sum",
    "avg",
    "trim",
    "ltrim",
    "rtrim",
    "coalesce",
    "ifnull",
    "nullif",
    "typeof",
    "instr",
    "like",
    "glob",
    "round",
    "abs",
    "sign",
    "total",
    "hex",
    "quote",
    "unicode",
    "char",
    "group_concat",
    "string_agg",
    "replace",
    "printf",
    "format",
    "iif",
    "concat",
    "concat_ws",
    "octet_length",
}


def _classify_sql_statements(query: str) -> Literal["empty", "single", "multiple"]:
    """Classify a SQL string as empty, a single statement, or multiple statements.

    Empty statements and comments do not establish a statement. Quoted
    strings/identifiers retain their semicolons; SQLite still validates syntax.
    """
    quote: str | None = None
    in_line_comment = False
    in_block_comment = False
    statement_started = False
    statement_terminated = False
    i = 0
    n = len(query)
    while i < n:
        c = query[i]
        next_c = query[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if c == "\n":
                in_line_comment = False
        elif in_block_comment:
            if c == "*" and next_c == "/":
                in_block_comment = False
                i += 1
        elif quote is not None:
            if c == quote:
                if quote != "]" and next_c == quote:
                    i += 1
                else:
                    quote = None
        elif c == "-" and next_c == "-":
            in_line_comment = True
            i += 1
        elif c == "/" and next_c == "*":
            in_block_comment = True
            i += 1
        elif c == ";":
            if statement_started:
                statement_terminated = True
        elif not c.isspace():
            if statement_terminated:
                return "multiple"
            statement_started = True
            if c in ("'", '"', "`", "["):
                quote = "]" if c == "[" else c
        i += 1
    return "single" if statement_started else "empty"


def _has_multiple_sql_statements(query: str) -> bool:
    return _classify_sql_statements(query) == "multiple"


def _available_tables_schema(conn: Any) -> dict[str, list[str]]:
    """Inspect available SQLite tables and columns dynamically via PRAGMA table_info."""
    conn.set_authorizer(None)
    try:
        tables: dict[str, list[str]] = {}
        for (table_name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ):
            cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table_name}")')]
            tables[str(table_name)] = cols
        return tables
    finally:
        conn.set_authorizer(_sql_read_only_authorizer)


def _first_nonfinite_column(row_dict: dict[str, Any]) -> str | None:
    for col, val in row_dict.items():
        if isinstance(val, float) and not math.isfinite(val):
            return col
    return None


def _sql_read_only_authorizer(
    action: int,
    param1: str | None,
    param2: str | None,
    db_name: str | None,
    trigger_or_view: str | None,
) -> int:
    import sqlite3

    sqlite_recursive = getattr(sqlite3, "SQLITE_RECURSIVE", 33)
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite_recursive):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        func_name = (param2 or "").lower()
        if func_name in _SAFE_SQL_FUNCTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


MAX_SQL_PAYLOAD_BYTES: int = 5 * 1024 * 1024
MAX_SQL_QUERY_FILE_BYTES: int = 1024 * 1024


def read_query_file(path: Path) -> str:
    """Read one bounded UTF-8 SQL file without scanning the target repository."""
    try:
        from tensor_grep.cli.symbols_cache_io import read_confined

        absolute = path.expanduser().absolute()
        parent = absolute.parent.resolve()
        data = read_confined(parent, parent / absolute.name, MAX_SQL_QUERY_FILE_BYTES)
    except OSError as exc:
        if f"file exceeds {MAX_SQL_QUERY_FILE_BYTES} bytes:" in str(exc):
            raise ValueError("SQL query file exceeds maximum size of 1 MiB") from exc
        raise ValueError(f"SQL query file unreadable: {path}: {exc}") from exc
    if len(data) > MAX_SQL_QUERY_FILE_BYTES:
        raise ValueError("SQL query file exceeds maximum size of 1 MiB")
    try:
        query = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("SQL query file must use UTF-8 encoding") from exc
    if not query.strip():
        raise ValueError("SQL query file is empty")
    return query


def _install_query_deadline_handler(
    conn: Any, deadline: float, *, clock: Any = None
) -> dict[str, bool]:
    """Install the query-execution deadline as a SQLite progress handler and return the mutable
    ``deadline_tripped`` flag the caller checks after the query completes or raises.

    Factored into its OWN module-level function (cleanup after Sol's audit) so this module has
    exactly ONE textual declaration of the progress-handler callback -- never two
    ``def progress_handler(): ...`` blocks that a diff-based static-analysis pass over an
    intermediate patch could read as a redeclaration/obscured-declaration.  Exercised by
    ``test_sql_cooperative_deadline_interruption`` (a real recursive CTE against a tight
    ``--deadline``, asserting the exact ``query_deadline_exceeded`` JSON shape and exit 2).

    Sol audit round 6: the caller installs this EXACTLY ONCE per connection, immediately before
    the real query runs, and removes it (``conn.set_progress_handler(None, 0)``) right after --
    never while the imports-reference probe or the imports pass are running (round 5's approach
    of installing a bounding handler before them, then re-installing a fresh one, still left the
    FIRST handler live during the imports pass's `executemany`/`commit`, so a large `imports`
    INSERT could be interrupted by a stale query-deadline clock outside the query's own error
    handler). The probe is bounded by the `SQL_LENGTH`/`COLUMN` limits instead (it never executes,
    only compiles); the imports pass is bounded by its own `--scan-deadline` checks. ``clock``
    (default ``time.monotonic``) is a test seam so a test can inject a deterministic counter
    without any real wall-clock sleep.
    """
    import time

    if clock is None:
        clock = time.monotonic

    query_deadline_monotonic = clock() + deadline
    deadline_tripped = {"hit": False}

    def progress_handler() -> int:
        if clock() >= query_deadline_monotonic:
            deadline_tripped["hit"] = True
            return 1
        return 0

    conn.set_progress_handler(progress_handler, 1000)
    return deadline_tripped


_SIGNATURE_MAX_CHARS = 200  # a minified source line can be megabytes long


def _detect_columns_read(conn: Any, query: str) -> set[tuple[str, str]]:
    """Prepare-only pass: which ``(table, column)`` pairs does *query* actually read?

    `count(*)` reads the pair ``(table, "")``.

    Perf finding : the imports pass added a +90% latency tax to EVERY
    `tg sql` call, including a bare ``SELECT * FROM symbols`` that never looks at `imports`. A
    substring/regex check on the query text would be a parser the real SQL grammar can always
    outrun (a CTE, a subquery, a comment containing the word "imports", a case difference). This
    instead asks SQLite itself: compile *query* with ``EXPLAIN`` (compiles the real statement,
    including every subquery/CTE/alias it references, but does not execute the resulting VDBE
    program) against a connection that already has the `imports` SCHEMA (empty) in place, with an
    authorizer that records every ``SQLITE_READ``. The authorizer callback
    receives SQLite's own resolved table name -- never an alias -- so `FROM imports AS i`, a CTE
    that selects from `imports`, and a sub-SELECT all resolve to the same `param1 == "imports"`
    check. Deliberately permissive (always returns ``SQLITE_OK``): this is pure detection, not
    enforcement -- the real run's `_sql_read_only_authorizer` still gates execution.

    A query that fails to even compile (bad syntax, or some `EXPLAIN`-incompatible shape) is
    reported as reading `imports` -- fail TOWARD building the table, never toward silently
    skipping a real dependency; the real run below will raise the identical error either way.
    """
    import sqlite3

    explain_query = query if query.strip().upper().startswith("EXPLAIN") else f"EXPLAIN {query}"
    read: set[tuple[str, str]] = set()

    def _detect_authorizer(
        action: int,
        param1: str | None,
        param2: str | None,
        db_name: str | None,
        trigger_or_view: str | None,
    ) -> int:
        if action == sqlite3.SQLITE_READ and param1:
            read.add((param1.lower(), param2 or ""))  # may be spelled as the user typed it
        return sqlite3.SQLITE_OK

    conn.set_authorizer(_detect_authorizer)
    try:
        conn.execute(explain_query)
    except sqlite3.Error:
        read.update({("imports", ""), ("symbols", "signature")})
    finally:
        conn.set_authorizer(None)
    return read


def _signatures(
    records: list[tuple[Any, ...]], deadline_monotonic: float, deadline_hit: Any
) -> list[str | None]:
    """The first line of each symbol row's definition; None for files not read by the deadline."""
    import time

    from tensor_grep.cli import lang_registry
    from tensor_grep.cli.repo_map import _read_source_text_cached

    lines_of: dict[str, list[str]] = {}
    found: list[str | None] = []
    for file, _, _, line, *_ in records:
        if file not in lines_of:
            if time.monotonic() >= deadline_monotonic:
                deadline_hit.hit = True
                found.append(None)
                continue
            try:
                source = _read_source_text_cached(file)
            except OSError:
                source = ""
            lines_of[file] = [
                text.strip()[:_SIGNATURE_MAX_CHARS]
                for text in lang_registry.split_source_lines(source)
            ]
        lines = lines_of[file]
        found.append(lines[line - 1] if 0 < line <= len(lines) else None)
    return found


def _run_imports_pass(
    repo_map: dict[str, Any],
    deadline_monotonic: float,
    *,
    lang_registry_module: Any,
    imports_with_lines_for_path: Any,
    infer_project_root: Any,
    max_parse_bytes: Any,
    resolve_raw_import_entry: Any,
    supported_languages: frozenset[str],
    norm_path: Any,
    clock: Any = None,
    unreadable_hit: Any = None,
) -> tuple[list[tuple[str, str, int, str | None]], bool, bool, bool, bool]:
    """The actual `imports` extraction+resolution pass -- ONLY called when
    `_detect_columns_read` says the query needs it .

    Defined as a MODULE-LEVEL function in `sql_query.py` (not `repo_map.py`) precisely so a test
    can spy on ITS entry point directly (`monkeypatch.setattr(sql_query, "_run_imports_pass",
    spy)`) without touching a `repo_map`/`main`/`mcp_server` symbol -- patching one of those three
    files' own attributes is what `test_bare_call_ratchet.py`'s retired-to-zero pins guard
    against (a prior round of this same PR re-tripped that ratchet exactly this way).

    Returns ``(import_records, imports_deadline_hit, imports_unsupported_files_hit, imports_parse_errors_hit, imports_oversize_skipped_hit)``. Line-aware
    raw extraction comes from `repo_map._imports_with_lines_for_path` (10 supported languages);
    resolution to a target file comes from `repo_map._resolve_raw_import_entry`, which reports
    honestly-unresolved (NULL) rather than guessing. Sol audit round 2, finding 4: resolution
    itself is memoized per (importing-file, repo-root, language, module, level, names, dynamic flags) --
    the same shape recurs constantly across repeated imports in a file.

    ``clock`` (Sol audit round 3, tests-only finding): a zero-arg callable returning a float,
    defaulting to `time.monotonic`. Injecting the clock HERE -- scoped to only this pass -- lets a
    test drive a deterministic counter (expire after exactly N resolve calls) without also
    slowing the repo-map SCAN this function is called after; a global `time.monotonic` patch
    (the prior round's approach) taxed both and made "did the cutoff land mid-file" a function of
    real wall-clock timing, not of the exact call the test meant to control.

    ``unreadable_hit`` (silent-loss ratchet fix, ci-local): an optional `repo_map._UnreadablePathFlag`
    the caller creates and inspects afterward -- the SAME mutable-out-param idiom
    `inventory.py`/`docs_coverage.py` use for the identical shape (a file the WALK already
    reported, but whose per-file `stat()` fails mid-pass: unreadable, vanished, or a broken
    symlink). Before this, that `stat()` failure fell back to `file_size = 0` and kept going,
    silently treating an unreadable file as "zero imports" instead of "imports not determined" --
    a truncated `imports` table that still reported `result_incomplete: false`.
    """
    import time

    if clock is None:
        clock = time.monotonic

    resolve_cache: dict[
        tuple[str, str, str, str, int, tuple[str, ...], bool, bool, int], dict[str, Any]
    ] = {}
    from tensor_grep.cli.repo_map import _rust_expand_local_uses
    from tensor_grep.cli.repo_map_python_submodules import _python_expand_submodules

    imports_deadline_hit = False
    imports_unsupported_files_hit = False
    imports_parse_errors_hit = False
    imports_oversize_skipped_hit = False
    import_records: list[tuple[str, str, int, str | None]] = []
    for file_str in repo_map.get("files", []):
        if clock() >= deadline_monotonic:
            imports_deadline_hit = True
            break
        file_path = Path(str(file_str))
        spec = lang_registry_module.spec_for_path(file_path)
        if spec is None:
            # A CODE file in an unregistered language (e.g. Kotlin) has imports we cannot
            # extract -- disclose it, never read it as "zero imports". A doc/config/text file
            # (README.md, commands.txt, pyproject.toml) has no imports at all: it is outside the
            # table's universe, and flagging it made nearly every real repo report INCOMPLETE.
            if file_path.suffix.lower() in _IMPORT_BEARING_SUFFIXES:
                imports_unsupported_files_hit = True
            continue
        if spec.language_id not in supported_languages:
            imports_unsupported_files_hit = True
            continue
        try:
            file_size = file_path.stat().st_size
        except OSError as exc:
            # The walk already reported this file, so it is inside the universe `tg sql` claims
            # to describe -- record it and SKIP, rather than silently substituting `file_size =
            # 0` and letting the file read as "genuinely has zero imports" (the silent-loss
            # ratchet's exact class: a loop that accumulates into a reported result must not
            # swallow a filesystem failure with no signal).
            if unreadable_hit is not None:
                unreadable_hit.record(exc)
            continue
        if file_size > max_parse_bytes():
            imports_oversize_skipped_hit = True
            continue
        if python_syntax_error_gap([file_path]) is not None:
            imports_parse_errors_hit = True
            continue
        try:
            # Sol audit (second silent-loss path): `_imports_with_lines_for_path` (repo_map.py)
            # reads the file itself and returns `[]` on `OSError` -- indistinguishable from
            # "genuinely has zero imports" to this caller, and changing that shared helper's
            # contract would affect its OTHER callers (`build_file_imports`, `tg imports`) that
            # already handle its `[]` differently. Instead, read the file OURSELVES first, inside
            # THIS pass's own `OSError` -> `_UnreadablePathFlag` handling (mirrors the `stat()`
            # probe two lines above -- same failure family, a read succeeding right after a
            # successful stat is not guaranteed: TOCTOU, a permission change, a vanished file). A
            # successful read here means the shared helper's OWN internal read will also succeed
            # (nothing changes the file between the two), so this never masks a genuine parse
            # failure inside the helper -- it only catches the read failing before the helper
            # even gets to try.
            file_path.read_bytes()
        except OSError as exc:
            if unreadable_hit is not None:
                unreadable_hit.record(exc)
            continue
        repo_root = infer_project_root(file_path)
        raw_entries = _python_expand_submodules(
            file_path,
            _rust_expand_local_uses(file_path, imports_with_lines_for_path(file_path), repo_root),
            repo_root,
        )
        file_deadline_hit = False
        for raw_entry in raw_entries:
            if clock() >= deadline_monotonic:
                imports_deadline_hit = True
                file_deadline_hit = True
                break
            raw_names = raw_entry.get("names")
            names_key = (
                tuple(str(n) for n in raw_names) if isinstance(raw_names, (list, tuple)) else ()
            )
            cache_key = (
                norm_path(str(file_path)),
                str(repo_root),
                str(spec.language_id),
                str(raw_entry.get("module", "")),
                int(raw_entry.get("level", 0) or 0),
                names_key,
                bool(raw_entry.get("dynamic", False)),
                bool(raw_entry.get("dynamic_unresolved", False)),
                # Rust `super::` depends on the inline `mod` the line sits in.
                int(raw_entry.get("line", 0) or 0) if spec.language_id == "rust" else 0,
            )
            cached = resolve_cache.get(cache_key)
            if cached is not None:
                resolved_entry = cached
            else:
                resolved_entry = resolve_raw_import_entry(
                    file_path, raw_entry, repo_root, str(spec.language_id)
                )
                resolve_cache[cache_key] = resolved_entry
            resolved_file = resolved_entry.get("resolved")
            import_records.append((
                norm_path(str(file_path)),
                str(resolved_entry.get("module", "")),
                int(raw_entry.get("line", 0) or 0),
                norm_path(str(resolved_file)) if resolved_file else None,
            ))
        if file_deadline_hit:
            break
    return (
        import_records,
        imports_deadline_hit,
        imports_unsupported_files_hit,
        imports_parse_errors_hit,
        imports_oversize_skipped_hit,
    )


def sql_command(
    arg1: str | None = typer.Argument(
        None, help="PATH to scan (default: .), or the QUERY string when passed alone."
    ),
    arg2: str | None = typer.Argument(None, help="QUERY string to execute when PATH is first."),
    query_file: Path | None = typer.Option(
        None, "--query-file", help="UTF-8 SQL file, at most 1 MiB; path defaults to ."
    ),
    limit: int = typer.Option(100, "--limit", "-n", min=1, help="Maximum rows to return."),
    max_repo_files: int = typer.Option(
        _DEFAULT_AGENT_REPO_SCAN_LIMIT,
        "--max-repo-files",
        min=1,
        help="Maximum repository files to scan for symbols.",
    ),
    deadline: float = typer.Option(
        2.0,
        "--deadline",
        min=0.1,
        callback=_validate_deadline_option,
        help="Query execution deadline in seconds (progress handler abort).",
    ),
    scan_deadline: float = typer.Option(
        30.0,
        "--scan-deadline",
        min=1.0,
        callback=_validate_deadline_option,
        help="Repository scan deadline in seconds.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    path_option: Annotated[
        str | None,
        typer.Option(
            "--path",
            help="Repository path to scan (alternative to positional PATH).",
        ),
    ] = None,
) -> None:
    """Query AST symbols and imports across a codebase using structured SQL in a read-only sandbox.

    Tables:
    - symbols(file, symbol, kind, line, end_line, language, signature)
    - imports(file, module, line, resolved_file)  (resolved_file is NULL when external or unresolved)

    Example JOIN: SELECT s.symbol, i.module FROM symbols s JOIN imports i ON s.file = i.file
    """
    import sqlite3
    import time

    from tensor_grep.cli import lang_registry
    from tensor_grep.cli.repo_map import (
        _SUPPORTED_FILE_DEPENDENCY_LANGUAGES,
        _imports_with_lines_for_path,
        _infer_project_root,
        _max_parse_bytes,
        _UnreadablePathFlag,
        build_repo_map,
    )
    from tensor_grep.cli.repo_map import _resolve_raw_import_entry as resolve_raw_import_entry

    def _looks_like_sql(text: str) -> bool:
        t = text.strip()
        while True:
            if t.startswith("--"):
                _, _, t = t.partition("\n")
                t = t.strip()
            elif t.startswith("/*"):
                _, _, t = t.partition("*/")
                t = t.strip()
            else:
                break
        return t.upper().startswith((
            "SELECT",
            "WITH",
            "EXPLAIN",
            "PRAGMA",
            "VALUES",
            "INSERT",
            "UPDATE",
            "DELETE",
            "CREATE",
            "DROP",
            "ALTER",
            "REPLACE",
            "ATTACH",
            "DETACH",
            "VACUUM",
            "BEGIN",
            "COMMIT",
            "ROLLBACK",
        ))

    def _safe_path_exists(candidate: str) -> bool:
        # ci-local (Linux, Python 3.12) finding: `Path.exists()` swallows ENOENT/ENOTDIR/EBADF
        # internally, but NOT `ENAMETOOLONG` -- a candidate string longer than the platform's
        # path-length limit (the over-length-QUERY arm routes a 10,000+ char SQL string through
        # here as a candidate "path") raises an uncaught `OSError` on Linux that never happens on
        # Windows (whose own path-length handling differs), so the SAME over-length-query
        # scenario produced a clean JSON error on Windows and an escaped traceback -- empty
        # stdout, no JSON to parse -- on Linux. A string that cannot even be STATTED is not a
        # valid path either way, so this treats any `OSError` here exactly like `Path.exists()`
        # already treats its own ignored errno list: "doesn't exist".
        try:
            return Path(candidate).expanduser().exists()
        except OSError:
            return False

    def _classify_target_path_error(exc: OSError) -> str:
        # Sol audit follow-up: split the final target-path `OSError` by errno rather than
        # reporting every non-ENOENT failure as "unreadable" -- a permission failure and a
        # malformed path string are different problems with different fixes (chmod/sudo vs.
        # "that path is not valid on this OS"), and lumping them together would send the reader
        # to fix permissions on a path that was never going to resolve regardless.
        import errno as _errno

        access_errnos = {_errno.EACCES, _errno.EPERM}
        invalid_errnos = {_errno.ENAMETOOLONG, _errno.EINVAL, _errno.ELOOP, _errno.ENOTDIR}
        if exc.errno in access_errnos:
            return "path_unreadable"
        if exc.errno in invalid_errnos:
            return "invalid_path"
        # Windows reports the same "malformed path string" family through `winerror`, not
        # `errno`: 123 = ERROR_INVALID_NAME, 206 = ERROR_FILENAME_EXCED_RANGE.
        if getattr(exc, "winerror", None) in (123, 206):
            return "invalid_path"
        # An OSError this classification doesn't recognize is still a real access-class failure
        # (not a genuine non-existence -- ENOENT never reaches this handler at all, see below)
        # -- fail toward disclosing it with its own errno/strerror rather than guessing which
        # bucket it belongs in.
        return "path_unreadable"

    def _emit_sql_cli_error(message: str, *, exit_code: int = 2) -> NoReturn:
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "error": message,
                        "rows": [],
                        "count": 0,
                        "truncated": False,
                        "result_incomplete": True,
                        "incomplete_reason": "query_error",
                    },
                    allow_nan=False,
                )
            )
        else:
            typer.echo(message, err=True)
        raise typer.Exit(code=exit_code)

    if query_file is not None:
        try:
            if arg2 is not None or (
                arg1 is not None and _looks_like_sql(arg1) and not _safe_path_exists(arg1)
            ):
                raise ValueError("--query-file cannot be combined with an inline SQL query")
            if path_option is not None and arg1 is not None:
                raise ValueError("--path cannot be combined with a positional PATH")
            query = read_query_file(query_file)
        except ValueError as exc:
            if json_output:
                typer.echo(
                    json.dumps(
                        {
                            "error": str(exc),
                            "rows": [],
                            "count": 0,
                            "truncated": False,
                            "result_incomplete": True,
                            "incomplete_reason": "query_error",
                        },
                        allow_nan=False,
                    )
                )
            else:
                typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        path = path_option if path_option is not None else (arg1 or ".")
    elif path_option is not None:
        if arg2 is not None:
            _emit_sql_cli_error("--path cannot be combined with a positional PATH")
        if arg1 is None:
            _emit_sql_cli_error("Provide an inline SQL query or --query-file")
        assert arg1 is not None
        path, query = path_option, arg1
    elif arg1 is None:
        _emit_sql_cli_error("Provide an inline SQL query or --query-file")
    elif arg2 is None:
        path, query = ".", arg1
    else:
        p1_exists = _safe_path_exists(arg1)
        p2_exists = _safe_path_exists(arg2)
        if p1_exists and not p2_exists:
            path, query = arg1, arg2
        elif p2_exists and not p1_exists:
            path, query = arg2, arg1
        elif _looks_like_sql(arg1) and not _looks_like_sql(arg2):
            path, query = arg2, arg1
        else:
            path, query = arg1, arg2

    target_path = Path(path)
    target_path_unreadable_exc: OSError | None = None
    try:
        target_path = target_path.expanduser().resolve()
        target_path_exists = target_path.exists()
    except OSError as exc:
        # Sol audit follow-up: the PRIOR blanket `except OSError: target_path_exists = False`
        # mapped a genuine access failure (PermissionError -- a directory a lower-privileged
        # user cannot even stat, EACCES is NOT in `pathlib._IGNORED_ERRNOS`) onto the exact same
        # "Path not found" message as a path that plain doesn't exist, hiding a real
        # unreadable-path condition behind a wrong-knob diagnosis (the user would try a
        # different path instead of fixing permissions). Only `_safe_path_exists` above (the
        # positional path-vs-query ROUTING probe, which never claims to know whether a path is
        # readable -- it only guesses which argument IS one) keeps the blanket OSError->False
        # fallback; this FINAL check, on the path the command is actually about to scan,
        # distinguishes the two.
        target_path_exists = False
        target_path_unreadable_exc = exc
    if target_path_unreadable_exc is not None:
        unreadable_exc = target_path_unreadable_exc
        error_code = _classify_target_path_error(unreadable_exc)
        label = "Path unreadable" if error_code == "path_unreadable" else "Invalid path"
        err_msg = f"{label}: {path} ({unreadable_exc.strerror or unreadable_exc})"
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "error": error_code,
                        "path": str(path),
                        "errno": unreadable_exc.errno,
                        "strerror": unreadable_exc.strerror or str(unreadable_exc),
                        "rows": [],
                        "count": 0,
                        "truncated": False,
                        "result_incomplete": True,
                        "incomplete_reason": "query_error",
                        "partial": True,
                    },
                    indent=2,
                    allow_nan=False,
                )
            )
        else:
            typer.echo(err_msg, err=True)
        raise typer.Exit(code=2)
    if not target_path_exists:
        err_msg = f"Path not found: {path}"
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "error": err_msg,
                        "rows": [],
                        "count": 0,
                        "truncated": False,
                        "result_incomplete": True,
                        "incomplete_reason": "query_error",
                    },
                    indent=2,
                    allow_nan=False,
                )
            )
        else:
            typer.echo(err_msg, err=True)
        raise typer.Exit(code=1)

    if query_file is None and len(query) > 10_000:
        err_msg = f"SQL query exceeds maximum length of 10000 characters (length: {len(query)})"
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "error": err_msg,
                        "rows": [],
                        "count": 0,
                        "truncated": False,
                        "result_incomplete": True,
                        "incomplete_reason": "query_error",
                    },
                    indent=2,
                    allow_nan=False,
                )
            )
        else:
            typer.echo(err_msg, err=True)
        raise typer.Exit(code=1)

    statement_status = _classify_sql_statements(query)
    if statement_status == "empty":
        _emit_sql_cli_error("SQL query must contain a statement.", exit_code=1)
    if statement_status == "multiple":
        _emit_sql_cli_error(
            "Multiple statements are not permitted. Execute a single query.", exit_code=1
        )

    deadline_monotonic = time.monotonic() + scan_deadline
    repo_map = build_repo_map(
        target_path,
        max_repo_files=max_repo_files,
        deadline_monotonic=deadline_monotonic,
    )
    from tensor_grep.cli import main as cli_main

    # The shared predicate also catches a --max-repo-files cap (scan_limit.possibly_truncated),
    # which a bare partial/result_incomplete read misses.
    map_scan_incomplete = cli_main._scan_incomplete(repo_map) or bool(
        repo_map.get("result_incomplete")
    )

    raw_symbols = repo_map.get("symbols", [])
    symbol_records = []
    lang_map = {
        ".py": "python",
        ".rs": "rust",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".mts": "typescript",
        ".cts": "typescript",
        ".js": "javascript",
        ".jsx": "javascript",
        ".go": "go",
        ".c": "c",
        ".cpp": "cpp",
        ".h": "c",
        ".hpp": "cpp",
        ".java": "java",
        ".php": "php",
        ".cs": "csharp",
    }

    def _norm_path(raw: str) -> str:
        # Sol audit round 2, finding 3: `resolved_file` must use the EXACT same path form as
        # `symbols.file`/`imports.file`, or `JOIN symbols s ON s.file = i.resolved_file` silently
        # returns zero rows even when resolution correctly found the file. Normalizing every
        # `file` column (both tables) through the identical `Path(...).resolve()` call the
        # resolver itself uses (`repo_map._resolved_path_str`) makes the three columns
        # byte-identical for the same on-disk file, regardless of which code path produced the
        # string first.
        try:
            return str(Path(raw).resolve())
        except OSError:
            return raw

    for item in raw_symbols:
        if not isinstance(item, dict):
            continue
        file_val = _norm_path(str(item.get("file", "")))
        sym_val = str(item.get("name") or item.get("symbol", ""))
        kind_val = str(item.get("kind", ""))
        line_val = int(item.get("line") or item.get("start_line", 0))
        end_line_val = int(item.get("end_line") or line_val)
        lang_val = item.get("language")
        if not lang_val:
            ext = Path(file_val).suffix.lower()
            if ext == ".h":
                lang_val = "c"
            else:
                spec = lang_registry.spec_for_path(file_val)
                lang_val = (
                    spec.language_id
                    if spec is not None
                    else lang_map.get(ext, ext.lstrip(".") or "unknown")
                )
        symbol_records.append((
            file_val,
            sym_val,
            kind_val,
            line_val,
            end_line_val,
            lang_val,
            None,
        ))

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("""
            CREATE TABLE symbols (
                file TEXT NOT NULL,
                symbol TEXT NOT NULL,
                kind TEXT NOT NULL,
                line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                language TEXT NOT NULL,
                signature TEXT
            );
        """)
        conn.execute("CREATE INDEX idx_symbols_file ON symbols(file);")
        conn.execute("CREATE INDEX idx_symbols_kind ON symbols(kind);")
        conn.execute("CREATE INDEX idx_symbols_name ON symbols(symbol);")

        conn.executemany(
            "INSERT INTO symbols (file, symbol, kind, line, end_line, language, signature) VALUES (?, ?, ?, ?, ?, ?, ?)",
            symbol_records,
        )

        conn.execute("""
            CREATE TABLE imports (
                file TEXT NOT NULL,
                module TEXT NOT NULL,
                line INTEGER NOT NULL,
                resolved_file TEXT
            );
        """)
        conn.execute("CREATE INDEX idx_imports_file ON imports(file);")
        conn.execute("CREATE INDEX idx_imports_module ON imports(module);")
        conn.commit()

        # Sol audit round 3: connection-wide limits and the query deadline/progress handler must
        # be in place BEFORE ANY statement is compiled on this connection -- including the
        # `EXPLAIN`-only detection probe below. Applying them only before the REAL execution left
        # `_detect_columns_read`'s compile running under SQLite's much larger DEFAULT
        # limits (unbounded `SQLITE_LIMIT_SQL_LENGTH`, 2000-column `SQLITE_LIMIT_COLUMN`).
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
        conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 100)
        conn.setlimit(
            sqlite3.SQLITE_LIMIT_SQL_LENGTH,
            MAX_SQL_QUERY_FILE_BYTES + 16 if query_file is not None else 10_000,
        )

        # Sol audit round 6: NO query-deadline progress handler is installed for the probe or the
        # imports pass. Round 5's approach (install a handler before the probe to bound it, then
        # re-install a fresh one before the real query) still left that FIRST handler live during
        # the imports pass's `executemany`/`commit` -- a large `imports` INSERT is real SQLite VM
        # work, so it could still be interrupted by a stale query-deadline clock OUTSIDE the
        # query's own error handler (an uncaught `sqlite3.OperationalError`, not the
        # `query_deadline_exceeded` JSON shape). The probe needs no progress handler at all: it is
        # an `EXPLAIN` compile, already bounded by the `SQL_LENGTH`/`COLUMN` limits above (no VM
        # execution happens). The imports pass needs no progress handler either: it is bounded by
        # its OWN `deadline_monotonic` (`--scan-deadline`) checks in `_run_imports_pass`, checked
        # before every file and every resolve call. The query-deadline handler is installed
        # EXACTLY ONCE, immediately before `conn.execute(query)` below, and removed right after --
        # so `--deadline` can only ever affect the query it names.

        # Perf finding : populating `imports` unconditionally taxed EVERY
        # `tg sql` call +90% (measured on src/tensor_grep), including a bare symbols-only SELECT.
        # `_detect_columns_read` asks SQLite's own authorizer whether *query* actually
        # touches `imports` (through any subquery/CTE/alias) BEFORE running the extraction pass;
        # `_run_imports_pass` -- the pass itself -- only runs when it does. Per-instruction:
        # imports incompleteness is reported ONLY when the pass actually ran.
        columns_read = _detect_columns_read(conn, query)
        imports_referenced = any(table == "imports" for table, _ in columns_read)
        symbols_deadline = SimpleNamespace(hit=False)
        if ("symbols", "signature") in columns_read:
            conn.executemany(
                "UPDATE symbols SET signature = ? WHERE rowid = ?",
                (
                    (text, row)
                    for row, text in enumerate(
                        _signatures(symbol_records, deadline_monotonic, symbols_deadline), 1
                    )
                ),
            )
            conn.commit()
        symbol_gaps: list[dict[str, Any]] = []
        if any(table == "symbols" for table, _ in columns_read):
            files = [
                Path(file) for file in [*repo_map.get("files", []), *repo_map.get("tests", [])]
            ]
            root = target_path.parent if target_path.is_file() else target_path
            limits: dict[str, Any] = {
                "deadline_monotonic": deadline_monotonic,
                "deadline_hit": symbols_deadline,
            }
            symbol_gaps = [
                *source_coverage_gaps(files, root, **limits),
                *missing_parser_gaps(files, root, **limits),
            ]
        # Only non-ASCII names can be missing from a file that is merely not UTF-8: name it, no more.
        blocking_gaps = [gap for gap in symbol_gaps if gap["reason"] != LOSSY_DECODE_REASON]
        symbols_incomplete = map_scan_incomplete or bool(blocking_gaps) or symbols_deadline.hit
        imports_deadline_hit = False
        imports_unsupported_files_hit = False
        imports_parse_errors_hit = False
        imports_oversize_skipped_hit = False
        imports_unreadable_hit = _UnreadablePathFlag()
        if imports_referenced:
            (
                import_records,
                imports_deadline_hit,
                imports_unsupported_files_hit,
                imports_parse_errors_hit,
                imports_oversize_skipped_hit,
            ) = _run_imports_pass(
                repo_map,
                deadline_monotonic,
                lang_registry_module=lang_registry,
                imports_with_lines_for_path=_imports_with_lines_for_path,
                infer_project_root=_infer_project_root,
                max_parse_bytes=_max_parse_bytes,
                resolve_raw_import_entry=resolve_raw_import_entry,
                supported_languages=_SUPPORTED_FILE_DEPENDENCY_LANGUAGES,
                norm_path=_norm_path,
                unreadable_hit=imports_unreadable_hit,
            )
            conn.executemany(
                "INSERT INTO imports (file, module, line, resolved_file) VALUES (?, ?, ?, ?)",
                import_records,
            )
            conn.commit()

        imports_incomplete = (
            imports_deadline_hit
            or imports_unsupported_files_hit
            or imports_parse_errors_hit
            or imports_oversize_skipped_hit
            or imports_unreadable_hit.hit
        )

        # Sol R4: combine BEFORE the text banner, the JSON flag, and the exit-2 gate below -- an
        # imports-only cutoff must read exactly like any other scan incompleteness, not a silent
        # partial `imports` table under a `result_incomplete: false` payload.
        scan_incomplete = symbols_incomplete or imports_incomplete

        # Sol audit round 2, finding 1: a machine-readable `incomplete_reason` list, not just the
        # human text banner -- an agent branching on JSON must be able to tell "the repo scan
        # itself was capped" apart from "the imports pass specifically hit its deadline" apart
        # from "some files were honestly unscannable for imports", since each implies a different
        # remediation.
        incomplete_reasons: list[str] = []
        if map_scan_incomplete:
            incomplete_reasons.append(
                cli_main._scan_truncation_warning(repo_map) or "repository scan was incomplete"
            )
        if blocking_gaps:
            incomplete_reasons.append("symbols_missing_files")
        if symbols_deadline.hit and not map_scan_incomplete:
            incomplete_reasons.append("symbols_deadline")
        if imports_deadline_hit:
            incomplete_reasons.append("imports_deadline")
        if imports_unsupported_files_hit:
            incomplete_reasons.append("imports_unsupported_files")
        if imports_parse_errors_hit:
            incomplete_reasons.append("imports_parse_errors")
        if imports_oversize_skipped_hit:
            incomplete_reasons.append("imports_oversize_skipped")
        if imports_unreadable_hit.hit:
            incomplete_reasons.append("imports_unreadable_files")

        conn.set_authorizer(_sql_read_only_authorizer)

        # Sol audit round 6: the query-deadline handler is installed EXACTLY ONCE, immediately
        # before the real query runs, and removed right after (in the `finally` below) -- never
        # live during the probe or the imports pass (see the comment above their call sites).
        # `--deadline` can therefore only ever interrupt the query it names.
        deadline_tripped = _install_query_deadline_handler(conn, deadline)

        try:
            cursor = conn.execute(query)
            if cursor.description:
                col_names = [d[0] for d in cursor.description]
                seen_cols: set[str] = set()
                dup_cols: list[str] = []
                for c in col_names:
                    if c in seen_cols and c not in dup_cols:
                        dup_cols.append(c)
                    seen_cols.add(c)
                if dup_cols:
                    err_msg = (
                        f"Query contains duplicate column name(s): {', '.join(repr(c) for c in dup_cols)}. "
                        "Use distinct column aliases."
                    )
                    if json_output:
                        typer.echo(
                            json.dumps(
                                {
                                    "error": err_msg,
                                    "rows": [],
                                    "count": 0,
                                    "truncated": False,
                                    "result_incomplete": True,
                                    "incomplete_reason": "query_error",
                                },
                                indent=2,
                                allow_nan=False,
                            )
                        )
                    else:
                        typer.echo(err_msg, err=True)
                    raise typer.Exit(code=1)
            else:
                col_names = []

            MAX_PAYLOAD_BYTES = MAX_SQL_PAYLOAD_BYTES
            rows: list[dict[str, Any]] = []
            output_truncated = False
            # Account for JSON envelope overhead (query, path, count, formatting indent)
            accumulated_bytes = min(2048, max(0, MAX_PAYLOAD_BYTES // 4))

            while True:
                row_tuple = cursor.fetchone()
                if row_tuple is None:
                    break
                if len(rows) >= limit:
                    output_truncated = True
                    break
                row_dict = dict(zip(col_names, row_tuple, strict=False))
                bad_col = _first_nonfinite_column(row_dict)
                if bad_col is not None:
                    err_msg = (
                        f"Non-finite floating-point value in column {bad_col!r} "
                        "cannot be represented in JSON."
                    )
                    if json_output:
                        typer.echo(
                            json.dumps(
                                {
                                    "error": err_msg,
                                    "rows": [],
                                    "count": 0,
                                    "truncated": False,
                                    "result_incomplete": True,
                                    "incomplete_reason": "query_error",
                                },
                                indent=2,
                                allow_nan=False,
                            )
                        )
                    else:
                        typer.echo(f"SQL error: {err_msg}", err=True)
                    raise typer.Exit(code=1)
                # Bound check using indented serialization overhead to guarantee strict 5MB adherence
                row_bytes = (
                    len(
                        json.dumps(row_dict, indent=4, default=str, allow_nan=False).encode("utf-8")
                    )
                    + 64
                )
                if accumulated_bytes + row_bytes > MAX_PAYLOAD_BYTES:
                    output_truncated = True
                    break
                accumulated_bytes += row_bytes
                rows.append(row_dict)

        except sqlite3.Error as exc:
            is_deadline = (
                deadline_tripped["hit"]
                or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
            )
            if is_deadline:
                payload = {
                    "error": "query_deadline_exceeded",
                    "deadline_exceeded": True,
                    "result_incomplete": True,
                    "incomplete_reason": "deadline",
                    "partial": True,
                    "rows": [],
                    "count": 0,
                    "truncated": False,
                }
                if json_output:
                    typer.echo(json.dumps(payload, indent=2, allow_nan=False))
                else:
                    typer.echo(
                        "Error: query deadline exceeded (query took longer than allocated time)",
                        err=True,
                    )
                raise typer.Exit(code=2) from exc
            else:
                err_msg = str(exc)
                if (
                    isinstance(exc, sqlite3.ProgrammingError)
                    and "one statement at a time" in err_msg.lower()
                ):
                    err_msg = "Multiple statements are not permitted. Execute a single query."
                if json_output:
                    error_payload: dict[str, Any] = {
                        "error": err_msg,
                        "rows": [],
                        "count": 0,
                        "truncated": False,
                        "result_incomplete": True,
                        "incomplete_reason": "query_error",
                    }
                    lower_err = err_msg.lower()
                    if "no such column" in lower_err or "no such table" in lower_err:
                        error_payload["available_tables"] = _available_tables_schema(conn)
                    typer.echo(json.dumps(error_payload, indent=2, allow_nan=False))
                else:
                    typer.echo(f"SQL error: {err_msg}", err=True)
                raise typer.Exit(code=1) from exc

        finally:
            # Sol audit round 6: remove the handler immediately after the query, regardless of
            # outcome, so it can never linger and affect anything else on this connection.
            conn.set_progress_handler(None, 0)

    finally:
        conn.close()

    is_incomplete = scan_incomplete or output_truncated
    payload = {
        "query": query,
        "path": str(path),
        "count": len(rows),
        "rows": rows,
        "truncated": output_truncated,
        "result_incomplete": is_incomplete,
        "partial": is_incomplete,
    }
    if scan_incomplete:
        payload["scan_incomplete"] = True
        payload["scan_truncated"] = True
        payload["incomplete_reason"] = incomplete_reasons
    if symbol_gaps:
        payload["resolution_gaps"] = symbol_gaps
    if imports_unreadable_hit.hit:
        # Mirrors inventory.py/docs_coverage.py's `unreadable_paths` shape (#276/#767/#768):
        # a bounded sample (never unbounded for a tree with thousands of denied paths) plus the
        # TRUE total count, which can exceed the sample length.
        payload["unreadable_paths"] = imports_unreadable_hit.sample
        payload["unreadable_paths_count"] = imports_unreadable_hit.count

    if json_output:
        encoded = json.dumps(payload, indent=2, default=str, allow_nan=False).encode("utf-8")
        while len(encoded) + 1 > MAX_PAYLOAD_BYTES and rows:
            rows.pop()
            output_truncated = True
            is_incomplete = True
            payload["rows"] = rows
            payload["count"] = len(rows)
            payload["truncated"] = True
            payload["result_incomplete"] = True
            payload["partial"] = True
            encoded = json.dumps(payload, indent=2, default=str, allow_nan=False).encode("utf-8")
        typer.echo(encoded.decode("utf-8"))
    else:
        # LEADING stdout disclosure (task #329 rule): the table below is partial repository data.
        # Sol audit round 2, finding 2: name WHICH table is partial -- an imports-only cutoff
        # (map_scan_incomplete False) must never claim "the symbols table", which would send a
        # reader investigating the wrong half of the sandbox.
        if scan_incomplete and not cli_main._emit_scan_incompleteness_banner(repo_map):
            if imports_incomplete and symbols_incomplete:
                table_desc = "symbols and imports tables hold"
            elif imports_incomplete:
                table_desc = "imports table holds"
            else:
                table_desc = "symbols table holds"
            where = "; ".join(
                f"{gap['language']}: {gap['reason']}"
                + (f" (e.g. {', '.join(gap['files_sample'])})" if "files_sample" in gap else "")
                for gap in blocking_gaps
            )
            if symbols_deadline.hit:
                where = where or "the scan stopped at its --scan-deadline"
            typer.echo(
                f"INCOMPLETE RESULT: {where or 'repository scan was incomplete'}; the {table_desc} "
                "partial repository data."
            )
        if not rows:
            if output_truncated:
                typer.echo("(0 rows [truncated])")
            else:
                typer.echo("0 rows returned.")
        else:
            headers = list(rows[0].keys())
            header_overhead = (
                sum(len(str(h).encode("utf-8")) for h in headers) + len(headers) * 3
            ) * 2 + 50
            if header_overhead > MAX_PAYLOAD_BYTES - 1:
                output_truncated = True
                is_incomplete = True
                typer.echo("(output [truncated]: table headers exceed payload limit)")
            else:
                widths = {h: len(str(h)) for h in headers}
                for r in rows:
                    for h in headers:
                        widths[h] = max(widths[h], len(str(r.get(h, ""))))

                header_line = " | ".join(str(h).ljust(widths[h]) for h in headers)
                sep_line = "-+-".join("-" * widths[h] for h in headers)

                if (
                    len(header_line.encode("utf-8")) + len(sep_line.encode("utf-8")) + 50
                    > MAX_PAYLOAD_BYTES - 1
                ):
                    output_truncated = True
                    is_incomplete = True
                    widths = {h: len(str(h)) for h in headers}
                    header_line = " | ".join(str(h).ljust(widths[h]) for h in headers)
                    sep_line = "-+-".join("-" * widths[h] for h in headers)
                    rendered_lines = [header_line, sep_line, "(0 rows [truncated])"]
                else:
                    rendered_lines = [header_line, sep_line]
                    current_bytes = (
                        len(header_line.encode("utf-8")) + len(sep_line.encode("utf-8")) + 2
                    )
                    emitted_rows = 0
                    for r in rows:
                        row_line = " | ".join(str(r.get(h, "")).ljust(widths[h]) for h in headers)
                        line_bytes = len(row_line.encode("utf-8")) + 1
                        if current_bytes + line_bytes + 50 > MAX_PAYLOAD_BYTES - 1:
                            output_truncated = True
                            is_incomplete = True
                            break
                        rendered_lines.append(row_line)
                        current_bytes += line_bytes
                        emitted_rows += 1

                    summary_line = f"({emitted_rows} row{'s' if emitted_rows != 1 else ''}{' [truncated]' if output_truncated else ''})"
                    rendered_lines.append(summary_line)

                full_text = "\n".join(rendered_lines)
                while (
                    len(full_text.encode("utf-8")) + 1 > MAX_PAYLOAD_BYTES
                    and len(rendered_lines) > 3
                ):
                    output_truncated = True
                    is_incomplete = True
                    rendered_lines.pop(len(rendered_lines) - 2)
                    summary_idx = len(rendered_lines) - 1
                    rendered_lines[summary_idx] = f"({len(rendered_lines) - 3} rows [truncated])"
                    full_text = "\n".join(rendered_lines)

                if len(full_text.encode("utf-8")) + 1 > MAX_PAYLOAD_BYTES:
                    output_truncated = True
                    is_incomplete = True
                    full_text = "(output [truncated]: payload limit exceeded)"

                typer.echo(full_text)

    if is_incomplete:
        raise typer.Exit(code=2)
