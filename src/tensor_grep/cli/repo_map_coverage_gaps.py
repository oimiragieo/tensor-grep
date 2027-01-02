"""Coverage-gap builders and the incompleteness mechanism for the symbol graph (wave-2a Part G1).

A symbol-graph answer is only trustworthy if every file it was supposed to read was actually read.
Four file-level causes used to drop a file from the answer with no trace: it was over the parse cap
(`TENSOR_GREP_MAX_PARSE_BYTES`), it did not parse (Python syntax error), it could not be read, or it
was not valid UTF-8 (undecodable bytes were replaced and an identifier may have been corrupted).

Every gap entry carries `affects_completeness` in {"never", "when_empty", "always"}. One helper,
`apply_coverage_gap_incompleteness`, turns the qualifying entries into `result_incomplete` (exit 2)
plus `incomplete_reason_class == "coverage_gap"`. An EMPTY answer is the only case where silence
reads as "proven absent", so a non-empty answer keeps exit 0 and only discloses the gap.

`repo_map` imports this module, so this module must not import `repo_map` at module level: the
builders take their `repo_map` helpers through a function-local import.
"""

from __future__ import annotations

import codecs
import contextlib
import re
import time
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.js_ts_scope_gap import js_ts_scope_gap
from tensor_grep.cli.navigation.constants import _THIRD_PARTY_DIR_NAMES
from tensor_grep.cli.repo_map_cache import _MTIME_CACHE_CLEAR_REGISTRY
from tensor_grep.cli.repo_map_input_provenance import resolved_input_path
from tensor_grep.cli.symbols_cache import (
    content_receipts_active,
    python_text_known_to_parse,
    read_content_bytes,
)

_SAMPLE_LIMIT = 5
_SKIPPED_FOLDER_MAX_FILES = 2000
_SKIPPED_FOLDER_MAX_BYTES = 32_000_000
_SKIPPED_FOLDER_MAX_SECONDS = 10
_SkippedFolder = tuple[Path, list[tuple[str, frozenset[str] | None]], bool]
_SKIPPED_FOLDER_NAMES: ContextVar[dict[Any, list[_SkippedFolder]] | None] = ContextVar(
    "skipped_folder_names", default=None
)
_NAME_RE = re.compile(r"\w+")
_REPLACEMENT_CHAR = chr(0xFFFD)

PARSE_CAP_REASON = "file(s) over TENSOR_GREP_MAX_PARSE_BYTES were not parsed (skipped, not absent)"
SYNTAX_ERROR_REASON = "python file(s) had syntax errors or could not be read and were not indexed"
UNREADABLE_REASON = "file(s) could not be read and were not indexed"
LOSSY_DECODE_REASON = "file(s) are not valid UTF-8; undecodable bytes were replaced and symbols in them may be missing"

_REMEDIATION = {
    "parse-cap": "raise TENSOR_GREP_MAX_PARSE_BYTES (bytes) or narrow PATH",
    "syntax-error": "fix the syntax error(s) in the listed file(s) or exclude them from PATH",
    "unreadable": "fix the file permissions or exclude the file(s) from PATH",
    "utf-16": "re-encode the listed file(s) as UTF-8 or exclude them from PATH",
    "lossy-decode": "re-encode the listed file(s) as UTF-8 or exclude them from PATH",
}
_REASON = {
    "parse-cap": PARSE_CAP_REASON,
    "syntax-error": SYNTAX_ERROR_REASON,
    "unreadable": UNREADABLE_REASON,
    "utf-16": "file(s) are UTF-16; no symbols were found in them",
    "lossy-decode": LOSSY_DECODE_REASON,
}


def language_coverage_gap_remediation(
    language: str, *, fail_closed: bool = False, import_resolution_only: bool = False
) -> str:
    """F12 fix: the remediation text must match what ACTUALLY happens for this gap.

    An unregistered-language file (``fail_closed=False``, no ``LanguageSpec`` at all) really does
    fall back to plain literal-text/regex matching -- see the generic ``else`` branch in the
    refs/callers scan loops. A registered-but-grammar-missing language with no regex fallback
    (``fail_closed=True``, e.g. Go when ``tree_sitter_go`` is not installed) produces ZERO rows
    for its files instead -- claiming a regex fallback there was simply false.

    ``import_resolution_only`` (audit #81 #4): a registered language whose grammar IS installed
    but whose ``LanguageSpec.import_update_target`` is ``None`` (Go today) -- defs/refs/callers
    all work normally, but the reverse-import-graph edge (``import_graph_consumers``) can never
    be computed for this language, so a zero count there must read as UNKNOWN, not proven-zero.
    """
    if fail_closed:
        return (
            f"tg has a '{language}' extractor registered but its required parser/grammar is not "
            f"installed -- refs/callers on a symbol whose definition or usage lives in a "
            f"{language} file currently produce NO rows for those files ('{language}' has no "
            "plain-text/regex fallback, unlike python/javascript/typescript/rust). Install the "
            f"missing '{language}' tree-sitter grammar package to restore coverage."
        )
    if import_resolution_only:
        return (
            f"tg has a '{language}' extractor registered and its parser/grammar is installed, "
            f"but no reverse-import resolver is wired for '{language}' yet -- `tg callers`/`tg "
            f"blast-radius` cannot discover a {language} file that consumes a symbol purely via "
            "an import statement (`import_graph_consumers` is always empty for this language). "
            "Direct-reference/call matches inside scanned files are unaffected. Treat a zero "
            f"import-graph-consumer count for a {language} definition as UNKNOWN, not "
            "proven-zero, until native reverse-import resolution ships."
        )
    return (
        f"tg has no parser-backed extractor registered for '{language}' files yet -- refs/"
        f"callers on a symbol whose definition or usage lives in a {language} file fall back to "
        "plain literal-text/regex matching (no import-graph resolution, no AST-verified call "
        "sites). Treat matches in these files as lower-confidence until native support ships."
    )


_language_coverage_gap_remediation = language_coverage_gap_remediation


def _language_coverage_gaps_for_universe(
    bounded_files: list[Path],
    scan_root: Path | None = None,
    *,
    deadline_monotonic: float | None = None,
    deadline_hit: Any = None,
) -> list[dict[str, Any]]:
    """Disclose unsupported languages, missing parsers, and absent import resolvers."""
    from tensor_grep.cli import repo_map as _rm

    gaps_by_language: dict[str, dict[str, Any]] = {}
    deadline_exceeded = False
    for current in bounded_files:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            deadline_exceeded = True
            if deadline_hit is not None:
                deadline_hit.hit = True
            break
        spec = lang_registry.spec_for_path(current)
        fail_closed = False
        import_resolution_only = False
        if spec is None:
            language = _rm._provider_language_for_path(current) or (
                current.suffix.lstrip(".").lower() or "unknown"
            )
            reason = "no registered language extractor for this file suffix"
        elif spec.parser_for_path is not None and spec.parser_for_path(current) is None:
            if spec.provenance_when_missing in {"regex-heuristic", "heuristic"}:
                continue
            language = spec.language_id
            reason = (
                "required parser/grammar is not installed for this language and it has no "
                "regex fallback (fail-closed)"
            )
            fail_closed = True
        elif spec.import_update_target is None:
            language = spec.language_id
            reason = (
                "registered language extractor has no reverse-import resolver -- "
                "import_graph_consumers can never be computed for this language"
            )
            import_resolution_only = True
        else:
            continue
        entry = gaps_by_language.setdefault(
            language,
            {
                "language": language,
                "reason": reason,
                "files_affected": 0,
                "remediation": language_coverage_gap_remediation(
                    language,
                    fail_closed=fail_closed,
                    import_resolution_only=import_resolution_only,
                ),
                "affects_completeness": "when_empty" if fail_closed else "never",
            },
        )
        entry["files_affected"] += 1
    if (
        not deadline_exceeded
        and deadline_monotonic is not None
        and time.monotonic() >= deadline_monotonic
    ):
        deadline_exceeded = True
        if deadline_hit is not None:
            deadline_hit.hit = True
    if deadline_exceeded:
        return sorted(
            gaps_by_language.values(),
            key=lambda item: (-int(item["files_affected"]), str(item["language"])),
        )
    scope_gap = js_ts_scope_gap(
        bounded_files,
        scan_root,
        deadline_monotonic=deadline_monotonic,
        deadline_hit=deadline_hit,
    )
    if scope_gap is not None:
        gaps_by_language.setdefault(
            str(scope_gap["language"]), {**scope_gap, "affects_completeness": "never"}
        )
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        if deadline_hit is not None:
            deadline_hit.hit = True
        return sorted(
            gaps_by_language.values(),
            key=lambda item: (-int(item["files_affected"]), str(item["language"])),
        )
    return sorted(
        [
            *gaps_by_language.values(),
            *source_coverage_gaps(
                bounded_files,
                scan_root,
                deadline_monotonic=deadline_monotonic,
                deadline_hit=deadline_hit,
            ),
        ],
        key=lambda item: (-int(item["files_affected"]), str(item["language"])),
    )


def _sample_name(path: Path, root: Path | None) -> str:
    if root is not None:
        try:
            return resolved_input_path(path).relative_to(resolved_input_path(root)).as_posix()
        except (OSError, ValueError):
            pass
    return path.as_posix()


def _stat_key(path: Path) -> tuple[str, int | None, int | None]:
    """(path, mtime_ns, size) -- an unstatable file keys as (path, None, None); the classifier
    then reports it as `unreadable`, so nothing is lost here."""
    try:
        stat = path.stat()
    except OSError:
        return (str(path), None, None)
    return (str(path), stat.st_mtime_ns, stat.st_size)


_MEMO: tuple[Any, dict[tuple[str, str], dict[str, Any]]] | None = None


def _clear_source_coverage_cache() -> None:
    global _MEMO
    _MEMO = None


_MTIME_CACHE_CLEAR_REGISTRY.append(_clear_source_coverage_cache)


def _classify(
    files: list[Path],
    root: Path | None,
    *,
    deadline_monotonic: float | None = None,
    deadline_hit: Any = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Memoised (last universe only): a render loop asks for the same universe many times."""
    global _MEMO
    from tensor_grep.cli import repo_map as _rm

    local_deadline = SimpleNamespace(hit=False)
    if content_receipts_active():
        result = _classify_uncached(
            files,
            root,
            deadline_monotonic=deadline_monotonic,
            deadline_hit=local_deadline,
        )
        if (
            not local_deadline.hit
            and deadline_monotonic is not None
            and time.monotonic() >= deadline_monotonic
        ):
            local_deadline.hit = True
        if local_deadline.hit and deadline_hit is not None:
            deadline_hit.hit = True
        return result
    signature_entries: list[tuple[str, int | None, int | None]] = []
    for current in files:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            local_deadline.hit = True
            break
        if lang_registry.spec_for_path(current) is not None:
            signature_entries.append(_stat_key(current))
    if (
        not local_deadline.hit
        and deadline_monotonic is not None
        and time.monotonic() >= deadline_monotonic
    ):
        local_deadline.hit = True
    if local_deadline.hit:
        if deadline_hit is not None:
            deadline_hit.hit = True
        return {}
    signature = tuple(signature_entries)
    key = (_rm._max_parse_bytes(), str(root), signature)
    memo = _MEMO
    if memo is not None and memo[0] == key:
        return memo[1]
    result = _classify_uncached(
        files,
        root,
        deadline_monotonic=deadline_monotonic,
        deadline_hit=local_deadline,
    )
    if (
        not local_deadline.hit
        and deadline_monotonic is not None
        and time.monotonic() >= deadline_monotonic
    ):
        local_deadline.hit = True
    if local_deadline.hit:
        if deadline_hit is not None:
            deadline_hit.hit = True
        return result
    _MEMO = (key, result)
    return result


_BARE_MARKS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)


def _classify_uncached(
    files: list[Path],
    root: Path | None,
    *,
    deadline_monotonic: float | None = None,
    deadline_hit: Any = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """One pass: bucket every spec-bearing file into at most the causes that hide it."""
    from tensor_grep.cli import repo_map as _rm

    cap = _rm._max_parse_bytes()
    buckets: dict[tuple[str, str], dict[str, Any]] = {}

    def record(kind: str, language: str, path: Path, cause: str | None = None) -> None:
        bucket = buckets.setdefault((kind, language), {"files": [], "causes": set()})
        bucket["files"].append(_sample_name(path, root))
        if cause:
            bucket["causes"].add(cause)

    for current in files:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            if deadline_hit is not None:
                deadline_hit.hit = True
            break
        spec = lang_registry.spec_for_path(current)
        if spec is None:
            continue
        language = spec.language_id
        try:
            size = _rm._file_size_with_receipt(current)
            if size <= 4 and read_content_bytes(str(current)) in _BARE_MARKS:
                continue  # a byte order mark and nothing else hides nothing
        except OSError:
            record("unreadable", language, current)
            continue
        if size > cap:
            record("parse-cap", language, current)
            continue
        try:
            text = _rm._read_source_text_cached(str(current))
        except OSError:
            record("unreadable", language, current)
            continue
        if current.suffix.lower() == ".py" and not python_text_known_to_parse(text):
            try:
                _rm._cached_ast_parse(text)
            except SyntaxError as exc:
                cause = type(exc.__cause__).__name__ if exc.__cause__ is not None else None
                record("syntax-error", language, current, cause)
        if text.count(chr(0)) * 3 > len(text):
            record("utf-16", language, current)
        elif _REPLACEMENT_CHAR in text:
            # A VALID UTF-8 file may legitimately contain a literal U+FFFD, so confirm with a
            # strict decode (only for files that already contain one -- rare).
            try:
                data = read_content_bytes(current)
                data.decode("utf-8-sig")
            except UnicodeDecodeError:
                utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
                record("utf-16" if utf16 else "lossy-decode", language, current)
            except OSError:
                record("unreadable", language, current)
    return buckets


def _entries(
    buckets: dict[tuple[str, str], dict[str, Any]], kinds: set[str]
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for (kind, language), bucket in buckets.items():
        if kind not in kinds:
            continue
        reason = _REASON[kind]
        if bucket["causes"]:
            reason = f"{reason} [{', '.join(sorted(bucket['causes']))}]"
        names = sorted(bucket["files"])
        entries.append({
            "language": language,
            "reason": reason,
            "files_affected": len(names),
            "files_sample": names[:_SAMPLE_LIMIT],
            "remediation": _REMEDIATION[kind],
            "affects_completeness": "when_empty",
        })
    return sorted(entries, key=lambda item: (-int(item["files_affected"]), str(item["language"])))


def source_coverage_gaps(
    files: list[Path],
    root: Path | None = None,
    *,
    deadline_monotonic: float | None = None,
    deadline_hit: Any = None,
) -> list[dict[str, Any]]:
    """Every file-level coverage gap (parse cap, syntax error, unreadable, lossy decode)."""
    return _entries(
        _classify(
            files,
            root,
            deadline_monotonic=deadline_monotonic,
            deadline_hit=deadline_hit,
        ),
        set(_REMEDIATION),
    )


def _ignore_rules_above(folder: Path, root: Path) -> tuple[Any, ...]:
    """The .gitignore files that apply to `folder`, from the top of its repository down."""
    from tensor_grep.cli import repo_map as _rm

    chain: list[Path] = []
    for parent in folder.parents:
        chain.append(parent)
        if (parent / ".git").exists():
            break
    else:  # not in a repository: the same rules as the walk
        chain = [parent for parent in chain if parent.is_relative_to(root)]
    return tuple(_rm._load_gitignore_matcher(str(parent)) for parent in reversed(chain))


def _names_in_file(path: Path) -> tuple[int, frozenset[str] | None]:
    """Bytes read and every identifier, or None when the file is too large or unreadable."""
    from tensor_grep.cli import repo_map as _rm

    try:
        if path.stat().st_size > _rm._SYMBOL_LITERAL_SEED_MAX_BYTES:
            return 0, None
        data = read_content_bytes(str(path))
    except OSError:
        return 0, None
    wide = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_BE)  # LE: as UTF-16
    if data.startswith(wide) and data not in _BARE_MARKS:
        return len(data), None  # its names cannot be read, so the folder counts as unchecked
    text = "" if b"\0" in data[:8192] else data.decode("utf-8", "replace")
    return len(data), frozenset(_NAME_RE.findall(text))


@contextlib.contextmanager
def reuse_skipped_folder_names() -> Iterator[None]:
    """Within one request, read the skipped folders once however many symbols are looked up."""
    token = _SKIPPED_FOLDER_NAMES.set({})
    try:
        yield
    finally:
        _SKIPPED_FOLDER_NAMES.reset(token)


def _look_into_skipped_folders(
    tops: list[str], root: Path, *, third_party: bool, deadline_monotonic: float | None
) -> list[_SkippedFolder]:
    """Per folder: language and identifiers of its source files, and whether all were read."""
    from tensor_grep.cli import repo_map as _rm
    from tensor_grep.io.directory_scanner import is_cache_folder

    memo = _SKIPPED_FOLDER_NAMES.get()
    key = (root, tuple(tops), third_party)
    if memo is not None and key in memo:
        return memo[key]
    looked = read = 0
    deadline = time.monotonic() + _SKIPPED_FOLDER_MAX_SECONDS
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)
    result: list[_SkippedFolder] = []
    for top in tops:
        sources: list[tuple[str, frozenset[str] | None]] = []
        complete = True
        walk = _rm._UnreadablePathFlag()
        walk.skipped.append(top)
        while walk.skipped and complete:
            folder = Path(walk.skipped.pop())
            if not third_party and folder.name.lower() in _THIRD_PARTY_DIR_NAMES:
                continue
            rules = _ignore_rules_above(folder, root)
            if is_cache_folder(folder) or _rm._stack_ignored(folder, is_dir=True, stack=rules):
                continue
            for current in _rm._iter_repo_bucket_files(
                folder, rules, unreadable_hit=walk, deadline_monotonic=deadline
            ):
                late = time.monotonic() >= deadline
                spec = lang_registry.spec_for_path(current)
                full = looked >= _SKIPPED_FOLDER_MAX_FILES or read >= _SKIPPED_FOLDER_MAX_BYTES
                if late or (spec is not None and full):
                    complete = False
                    break
                if spec is not None:
                    looked += 1
                    size, names = _names_in_file(current)
                    read += size
                    sources.append((spec.language_id, names))
        result.append((Path(top), sources, complete and not walk.hit))
    if memo is not None:
        memo[key] = result
    return result


def skipped_folders_with_files(
    tops: list[str], root: Path, *, deadline_monotonic: float | None
) -> list[str]:
    """Folders the walk skipped by name that hold files, without third-party and ignored ones."""
    from tensor_grep.cli import repo_map as _rm
    from tensor_grep.io.directory_scanner import is_cache_folder

    folders: list[str] = []
    for top in tops:
        walk = _rm._UnreadablePathFlag()
        walk.skipped.append(top)
        while walk.skipped:
            folder = Path(walk.skipped.pop())
            if folder.name.lower() in _THIRD_PARTY_DIR_NAMES:
                continue
            rules = _ignore_rules_above(folder, root)
            if is_cache_folder(folder) or _rm._stack_ignored(folder, is_dir=True, stack=rules):
                continue
            found = _rm._iter_repo_bucket_files(
                folder, rules, unreadable_hit=walk, deadline_monotonic=deadline_monotonic
            )
            placeholders = (".gitkeep", ".keep", ".gitignore")
            if any(path.name not in placeholders for path in found) or walk.hit:
                folders.append(_sample_name(Path(top), root))
                break
    more = len(folders) - _SAMPLE_LIMIT
    return folders[:_SAMPLE_LIMIT] + ([f"and {more} more"] if more > 0 else [])


def skipped_folder_gaps(
    repo_map: dict[str, Any],
    symbol: str,
    *,
    third_party: bool,
    deadline_monotonic: float | None,
) -> list[dict[str, Any]]:
    """Folders the walk skipped by name (`build`, `vendor`, ...) whose source contains `symbol`.

    Only for an EMPTY answer: this reads files in the folders. Third-party code can define a symbol
    but does not use the project's own."""
    from tensor_grep.cli import repo_map as _rm

    root = _rm._repo_map_root_dir(repo_map)
    wanted = set(_NAME_RE.findall(symbol))
    folders: list[str] = []
    languages: dict[str, int] = {}
    for top, sources, complete in _look_into_skipped_folders(
        repo_map.get("skipped_folders", []),
        root,
        third_party=third_party,
        deadline_monotonic=deadline_monotonic,
    ):
        found = [language for language, names in sources if names is None or wanted <= names]
        if found or not complete:
            folders.append(_sample_name(top, root))
        for language in found:
            languages[language] = languages.get(language, 0) + 1
    if not folders:
        return []
    names = ", ".join(folders[:_SAMPLE_LIMIT])
    unfinished = "" if languages else " and the check for the name hit a time, file or access limit"
    return [
        {
            "language": max(languages, key=lambda item: languages[item]) if languages else "source",
            "reason": f"not searched, because tg skips these folders by name{unfinished}: {names}",
            "files_affected": sum(languages.values()),
            "files_sample": folders[:_SAMPLE_LIMIT],
            "remediation": f"pass the folder as PATH to search it: {names}",
            "affects_completeness": "when_empty",
        }
    ]


def python_syntax_error_gap(files: list[Path], root: Path | None = None) -> dict[str, Any] | None:
    """The Python syntax-error / unparseable gap for `files`, or None."""
    found = _entries(_classify(files, root), {"syntax-error"})
    return found[0] if found else None


def mark_incomplete(
    payload: dict[str, Any], *, remediation: str, reason: str, reason_class: str | None = None
) -> None:
    """`_mark_result_incomplete` plus a stored reason (and class); never clobbers an earlier cause."""
    from tensor_grep.cli import repo_map as _rm

    _rm._mark_result_incomplete(payload, remediation=remediation)
    payload.setdefault("incomplete_reason", reason)
    if reason_class is not None and "incomplete_reason_class" not in payload:
        payload["incomplete_reason_class"] = reason_class


# Every key a payload kind counts as "the answer". An answer is EMPTY only when all are empty.
_ANSWER_KEYS = {
    "refs": ("references", "string_refs"),
    "callers": ("callers", "import_graph_consumers"),
    "source": ("sources",),
    "imports": ("imports",),
    "importers": ("importers",),
    "file-api": ("symbols",),
}


def answer_empty(payload: dict[str, Any], kind: str) -> bool:
    """Whether the payload's whole result set for `kind` is empty (never just the headline list)."""
    return not any(payload.get(key) for key in _ANSWER_KEYS[kind])


def blocking_gaps(gaps: list[dict[str, Any]], *, answer_empty: bool) -> list[dict[str, Any]]:
    return [
        gap
        for gap in gaps
        if gap.get("affects_completeness") == "always"
        or (answer_empty and gap.get("affects_completeness") == "when_empty")
    ]


def apply_coverage_gap_incompleteness(
    payload: dict[str, Any], gaps: list[dict[str, Any]], *, answer_empty: bool
) -> None:
    """Flip `result_incomplete` (+ class `coverage_gap`) when a qualifying gap blocks the answer.

    An EARLIER cause (a scan limit, a deadline, an unreadable path) owns reason/class/remediation;
    the gaps stay disclosed in `resolution_gaps` but never get mixed into that cause."""
    blocking = blocking_gaps(gaps, answer_empty=answer_empty)
    if not blocking or payload.get("result_incomplete") or payload.get("partial"):
        return
    why = "; ".join(
        f"{gap.get('files_affected', 0)} {gap['language']} file(s): {gap['reason']}"
        for gap in blocking
    )
    mark_incomplete(
        payload,
        remediation=str(blocking[0]["remediation"]),
        reason=why,
        reason_class="coverage_gap",
    )


def copy_coverage_gap_state(payload: dict[str, Any], source: dict[str, Any]) -> None:
    """Carry the computed gaps and the incompleteness cause fields onto a freshly built envelope.

    Verbatim, and never over an earlier cause already stamped on `payload`."""
    gaps = source.get("resolution_gaps")
    if isinstance(gaps, list) and gaps:
        payload["resolution_gaps"] = [dict(gap) for gap in gaps]
    if not source.get("result_incomplete"):
        return
    payload["result_incomplete"] = True
    for key in ("incomplete_reason", "incomplete_reason_class", "scan_remediation"):
        if source.get(key) and not payload.get(key):
            payload[key] = source[key]


def inherit_coverage_gap(payload: dict[str, Any], source: dict[str, Any]) -> bool:
    """Blast-radius: adopt a callers/defs payload's BLOCKING coverage gap (not a caller-scan ceiling).

    Returns True when `source` is incomplete because of a coverage gap (cause fields copied
    verbatim, `coverage_gap_limit` stamped for the scan-incomplete exit gate, and no
    `caller_scan_truncated`); False for any other cause so the caller keeps its own handling."""
    if (
        not source.get("result_incomplete")
        or source.get("incomplete_reason_class") != "coverage_gap"
    ):
        return False
    from tensor_grep.cli import repo_map as _rm

    remediation = str(source.get("scan_remediation") or "")
    if not (payload.get("result_incomplete") or payload.get("partial")):
        _rm._mark_result_incomplete(payload, remediation=remediation)
        payload["incomplete_reason"] = source.get("incomplete_reason", "")
        payload["incomplete_reason_class"] = "coverage_gap"
    sample: list[str] = []
    for gap in payload.get("resolution_gaps") or source.get("resolution_gaps") or []:
        if gap.get("affects_completeness") in {"when_empty", "always"}:
            sample.extend(str(name) for name in gap.get("files_sample", []))
    payload["coverage_gap_limit"] = {
        "possibly_truncated": True,
        "reason_class": "coverage_gap",
        "reason": str(source.get("incomplete_reason", "")),
        "files_sample": sample[:_SAMPLE_LIMIT],
        "remediation": remediation,
    }
    return True


def universe_gaps(
    files: list[Path],
    root: Path | None,
    *,
    deadline_monotonic: float | None = None,
    deadline_hit: Any = None,
) -> list[dict[str, Any]]:
    """Blocking-capable coverage gaps (grammar missing, parse cap, syntax, unreadable, decode)."""
    return [
        gap
        for gap in _language_coverage_gaps_for_universe(
            files,
            root,
            deadline_monotonic=deadline_monotonic,
            deadline_hit=deadline_hit,
        )
        if gap.get("affects_completeness") != "never"
    ]


def missing_parser_gaps(
    files: list[Path], root: Path | None, **limits: Any
) -> list[dict[str, Any]]:
    """Languages whose symbols are all missing because their parser is not installed."""
    gaps = _language_coverage_gaps_for_universe(files, root, **limits)
    return [gap for gap in gaps if "(fail-closed)" in gap["reason"]]


def target_file_gaps(target: Path) -> list[dict[str, Any]]:
    """Blocking-capable coverage gaps for ONE file."""
    return universe_gaps([target], target.parent)


def attach_importer_coverage(
    payload: dict[str, Any],
    repo_map: dict[str, Any],
    files: list[str],
    root: Path,
    target: Path,
    *,
    answer_empty: bool,
    unresolved_rust: list[str],
    unresolved_js_ts: list[str],
) -> None:
    """`tg importers`: an EMPTY answer is unknown when a candidate importer was skipped or the
    target's language has no reverse-import resolver at all."""
    gaps = [*repo_map.get("resolution_gaps", []), *universe_gaps([Path(f) for f in files], root)]
    for language, what, unresolved in (
        ("rust", "a local `use` path", unresolved_rust),
        ("javascript-typescript", "a relative import", unresolved_js_ts),
    ):
        if not unresolved:
            continue
        gaps.append({
            "language": language,
            "reason": f"{what} could not be resolved to a file",
            "files_affected": len(unresolved),
            "files_sample": [_sample_name(Path(name), root) for name in unresolved[:_SAMPLE_LIMIT]],
            "remediation": "Search the sampled files for the module name (tg search).",
            "affects_completeness": "when_empty",
        })
    payload["resolution_gaps"] = gaps
    apply_coverage_gap_incompleteness(payload, gaps, answer_empty=answer_empty)
    spec = lang_registry.spec_for_path(target)
    if (
        answer_empty
        and spec is not None
        and spec.import_update_target is None
        and not (payload.get("result_incomplete") or payload.get("partial"))
    ):
        mark_incomplete(
            payload,
            remediation=language_coverage_gap_remediation(
                spec.language_id, import_resolution_only=True
            ),
            reason=f"no reverse-import resolver for {spec.language_id}; 0 importers is UNKNOWN",
            reason_class="coverage_gap",
        )


def attach_target_gaps(payload: dict[str, Any], target: Path, *, answer_empty: bool) -> None:
    """Single-file commands (`imports`, `file-api`, the capsule's primary file): disclose the
    target's gaps and block only an EMPTY answer; an earlier cause keeps precedence."""
    gaps = target_file_gaps(target)
    if gaps:
        payload["resolution_gaps"] = gaps
        apply_coverage_gap_incompleteness(payload, gaps, answer_empty=answer_empty)


def apply_answer_gaps(payload: dict[str, Any], kind: str) -> None:
    """Apply the payload's own `resolution_gaps`, judging emptiness from its whole result set."""
    apply_coverage_gap_incompleteness(
        payload, payload.get("resolution_gaps", []), answer_empty=answer_empty(payload, kind)
    )


def attach_found_answer_gaps(
    payload: dict[str, Any],
    repo_map: dict[str, Any],
    *,
    deadline_monotonic: float | None = None,
    deadline_hit: Any = None,
) -> None:
    """Disclose (never block on) the blocking-capable gaps on a FOUND defs answer."""
    from tensor_grep.cli import repo_map as _rm

    files, tests = _rm._repo_map_file_and_test_universe(repo_map)
    gaps = universe_gaps(
        [*files, *tests],
        _rm._repo_map_root_dir(repo_map),
        deadline_monotonic=deadline_monotonic,
        deadline_hit=deadline_hit,
    )
    if gaps:
        payload["resolution_gaps"] = gaps
        apply_coverage_gap_incompleteness(payload, gaps, answer_empty=False)
