"""Guard / fallback for `-o` / `--replace` output.

With rg available, `RipgrepBackend` answers a structured `-o` / `-r` request from rg's `--json`
data through the rg-compatible printer in `backends/rg_json_render.py` (rules proven against rg's
own plain output by a differential fuzz); those lines carry `rg_kind`.

Without rg the pipeline keeps serving `-o` / `-r` from the engine it selected, exactly as main
did: such lines have no `rg_kind`, and this module applies main's own post-processing to them
(`_replace_lines` / `_only_matching_lines`, moved here verbatim from `cli/main.py`). The rg printer
must never turn a request main served into an error.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.cli import rg_replacement as _rg_replacement
from tensor_grep.core.case_semantics import (
    case_regex_flags,
    effective_ignore_case,
)
from tensor_grep.core.result import is_context_match

if TYPE_CHECKING:
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import MatchLine


_PY_WORD_CHAR_RE = re.compile(r"\w")


def _is_rust_word_char(ch: str) -> bool:
    cat = unicodedata.category(ch)
    return (
        cat[0] == "L" or cat in {"Nd", "Nl", "Mn", "Mc", "Me", "Pc"} or ch in ("\u200c", "\u200d")
    )


def _has_rust_word_boundaries(text: str, start: int, end: int) -> bool:
    if start > 0 and _is_rust_word_char(text[start - 1]):
        return False
    return not (end < len(text) and _is_rust_word_char(text[end]))


def _word_boundary_lookarounds(text: str | None) -> tuple[str, str]:
    if not text or text.isascii():
        return r"(?<!\w)", r"(?!\w)"
    chars = set(text)
    excluded = sorted(c for c in chars if not _is_rust_word_char(c) and _PY_WORD_CHAR_RE.match(c))
    included = sorted(c for c in chars if _is_rust_word_char(c) and not _PY_WORD_CHAR_RE.match(c))
    left = r"(?<!\w)"
    right = r"(?!\w)"
    if excluded:
        exc_cls = "".join(re.escape(c) for c in excluded)
        left = rf"(?:(?<!\w)|(?<=[{exc_cls}]))"
        right = rf"(?:(?!\w)|(?=[{exc_cls}]))"
    if included:
        inc_cls = "".join(re.escape(c) for c in included)
        left = rf"{left}(?<![{inc_cls}])"
        right = rf"{right}(?![{inc_cls}])"
    return left, right


def _regex(pattern: str, config: SearchConfig, text: str | None = None) -> re.Pattern[str]:
    flags = case_regex_flags(config, pattern, strict=False)
    body = re.escape(pattern) if config.fixed_strings else pattern
    if config.line_regexp:
        body = f"^(?:{body})$"
    if config.word_regexp:
        left, right = _word_boundary_lookarounds(text)
        body = rf"{left}(?:{body}){right}"
    return re.compile(body, flags)


def _replace_line(match: MatchLine, pattern: str, config: SearchConfig) -> MatchLine:
    replacement = config.replace_str or ""
    regex = _regex(pattern, config, text=match.text)
    if (
        config.fixed_strings
        and "$" not in replacement
        and not config.word_regexp
        and not config.line_regexp
    ):
        if regex.flags & re.IGNORECASE:
            new_text = re.sub(
                re.escape(pattern),
                replacement.replace("\\", r"\\"),
                match.text,
                flags=re.IGNORECASE,
            )
        else:
            new_text = match.text.replace(pattern, replacement)
        return replace(match, text=new_text)

    if config.word_regexp:
        pieces: list[str] = []
        cursor = 0
        for found in iter_rust_regex_matches(regex, match.text, word_regexp=True):
            start, end = found.span()
            pieces.append(match.text[cursor:start])
            pieces.append(_rg_replacement.expand_ripgrep_replacement(replacement, found))
            cursor = end
        pieces.append(match.text[cursor:])
        return replace(match, text="".join(pieces))

    def _expand(current: re.Match[str]) -> str:
        return _rg_replacement.expand_ripgrep_replacement(replacement, current)

    return replace(match, text=regex.sub(_expand, match.text))


def _only_matching_line(match: MatchLine, pattern: str, config: SearchConfig) -> list[MatchLine]:
    compiled = _regex(pattern, config, text=match.text)
    extracted: list[MatchLine] = []
    replacement = config.replace_str
    for found in iter_rust_regex_matches(
        compiled, match.text, word_regexp=bool(config.word_regexp)
    ):
        raw_span = found.group(0)
        if replacement is not None:
            if config.fixed_strings and "$" not in replacement:
                span_text = replacement
            else:
                span_text = _rg_replacement.expand_ripgrep_replacement(replacement, found)
        else:
            span_text = raw_span
        extracted.append(replace(match, text=span_text))
    return extracted


def post_process_matches(
    matches: list[MatchLine], pattern: str, config: SearchConfig, only_matching: bool
) -> list[MatchLine]:
    """Lines rg rendered (``rg_kind`` set) pass through; engine lines get `-o` / `-r` processing."""
    if not (only_matching or config.replace_str is not None):
        return matches
    effective_invert = bool(config.invert_match and not config.no_invert_match)
    out: list[MatchLine] = []
    for match in matches:
        if match.rg_kind is not None:
            out.append(match)
            continue
        is_ctx = is_context_match(match)
        # In normal mode, context lines don't match the pattern; in `-v` mode, inverted lines
        # (non-context) don't match while context lines ARE the lines that matched the pattern.
        if (not effective_invert and is_ctx) or (effective_invert and not is_ctx):
            out.append(match)
            continue
        if match.submatches:
            submatch_cfg = (
                replace(config, only_matching=True)
                if only_matching and not config.only_matching
                else config
            )
            out.extend(apply_rg_submatches_to_match(match, match.submatches, submatch_cfg))
        elif only_matching:
            out.extend(_only_matching_line(match, pattern, config))
        elif config.replace_str is not None:
            out.append(_replace_line(match, pattern, config))
        else:
            out.append(match)
    return out


def iter_rust_regex_matches(
    compiled: re.Pattern[str], text: str, *, word_regexp: bool = False
) -> list[re.Match[str]]:
    """Return leftmost non-overlapping matches matching Rust regex::Regex::find_iter."""
    matches: list[re.Match[str]] = []
    pos = 0
    last_nonempty_end: int | None = None
    while pos <= len(text):
        found = compiled.search(text, pos)
        if found is None:
            break
        start, end = found.span()
        if start == end:
            if last_nonempty_end is not None and start == last_nonempty_end:
                pos += 1
                continue
            if not word_regexp or _has_rust_word_boundaries(text, start, end):
                matches.append(found)
            pos = end + 1
        else:
            if word_regexp and not _has_rust_word_boundaries(text, start, end):
                pos = end
                continue
            matches.append(found)
            pos = end
            last_nonempty_end = end
    return matches


def pattern_needs_rg_case_folding(pattern: str, text: str, config: Any) -> bool:
    from tensor_grep.backends.base import BackendExecutionError

    if pattern.isascii() and text.isascii():
        return False
    try:
        if effective_ignore_case(config, pattern, strict=True):
            return True
    except BackendExecutionError:
        return True
    return not config.fixed_strings and "(?i" in pattern


def needs_rg_span_extraction(
    matches: Sequence[Any], search_patterns: Sequence[str], config: Any
) -> bool:
    for match in matches:
        is_ctx = (
            getattr(match, "citation_matched", None) is False
            or getattr(match, "rg_kind", None) == "context"
        )
        if is_ctx or getattr(match, "rg_kind", None) is not None:
            continue
        if any(pattern_needs_rg_case_folding(pat, match.text, config) for pat in search_patterns):
            return True
    return False


def _decode_rg_submatch_bytes(field: object) -> bytes:
    from tensor_grep.backends.rg_json_render import field_bytes

    raw = field_bytes(field)
    return raw if raw is not None else b""


def apply_rg_submatches_to_match(
    match: Any,
    submatches: Sequence[dict[str, Any]],
    config: Any,
    *,
    raw_line_bytes: bytes | None = None,
) -> list[Any]:
    if config.only_matching:
        out: list[Any] = []
        for sub in submatches:
            if config.replace_str is None:
                span_text = _decode_rg_submatch_bytes(sub.get("match")).decode(
                    "utf-8", errors="replace"
                )
            elif "replacement" in sub:
                span_text = _decode_rg_submatch_bytes(sub.get("replacement")).decode(
                    "utf-8", errors="replace"
                )
            else:
                span_text = str(config.replace_str)
            out.append(replace(match, text=span_text))
        return out

    line_bytes = raw_line_bytes if raw_line_bytes is not None else match.text.encode("utf-8")
    pieces: list[bytes] = []
    cursor = 0
    for sub in submatches:
        start = int(sub["start"])
        end = int(sub["end"])
        pieces.append(line_bytes[cursor:start])
        if "replacement" in sub:
            pieces.append(_decode_rg_submatch_bytes(sub.get("replacement")))
        else:
            pieces.append((config.replace_str or "").encode("utf-8"))
        cursor = end
    pieces.append(line_bytes[cursor:])
    return [replace(match, text=b"".join(pieces).decode("utf-8", errors="replace"))]


def rg_run_json_submatches(
    target: str,
    search_patterns: list[str],
    config: Any,
    *,
    stdin_bytes: bytes | None = None,
) -> dict[int, tuple[bytes, tuple[dict[str, Any], ...]]]:
    import dataclasses

    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.cpu_backend import _verify_no_link_ancestry
    from tensor_grep.backends.rg_json_render import field_bytes, strip_record_terminator
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli.subprocess_policy import (
        configured_ripgrep_timeout_seconds,
        decode_protocol_output,
        run_subprocess,
    )

    rg = RipgrepBackend()
    if not rg.is_available():
        raise BackendExecutionError(
            "a case-insensitive search over non-ASCII text needs rg's Unicode case folding and "
            "the 'rg' backend is unavailable; refusing to emit spans that may differ"
        )
    if stdin_bytes is None and not getattr(config, "follow", False):
        _verify_no_link_ancestry(Path(target))
    rg_cfg = dataclasses.replace(
        config,
        only_matching=False,
        count=False,
        count_matches=False,
        context=None,
        before_context=None,
        after_context=None,
        max_count=None,
        files_with_matches=False,
        files_without_match=False,
        list_files=False,
        query_pattern=search_patterns[0],
        regexp=list(search_patterns) if len(search_patterns) > 1 else None,
    )
    cmd = rg._build_cmd(
        file_path=target,
        pattern=search_patterns[0],
        config=rg_cfg,
        json_mode=True,
    )
    proc = run_subprocess(
        cmd,
        input=stdin_bytes,
        capture_output=True,
        text=False,
        check=False,
        timeout_seconds=configured_ripgrep_timeout_seconds(),
    )
    rg._classify_rg_returncode(proc, has_partial_output=False)
    stdout = decode_protocol_output(proc.stdout)
    delim = b"\0" if getattr(config, "null_data", False) else b"\n"
    by_line: dict[int, tuple[bytes, tuple[dict[str, Any], ...]]] = {}
    for raw_line in stdout.split("\n"):
        if not raw_line.strip():
            continue
        try:
            record = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if record.get("type") != "match":
            continue
        data = record.get("data") or {}
        line_no = int(data.get("line_number", 0))
        raw_bytes = field_bytes(data.get("lines"))
        line_bytes = strip_record_terminator(raw_bytes, delim) if raw_bytes is not None else b""
        raw_subs = data.get("submatches") or ()
        subs = tuple(s for s in raw_subs if isinstance(s, dict))
        by_line[line_no] = (line_bytes, subs)
    return by_line


def lookup_rg_match_submatches(
    match: Any,
    search_patterns: list[str],
    config: Any,
    rg_file_cache: dict[str, dict[int, tuple[bytes, tuple[dict[str, Any], ...]]]],
) -> tuple[bytes, tuple[dict[str, Any], ...]]:
    file_path = getattr(match, "file", "")
    if file_path and Path(file_path).is_file():
        file_subs = rg_file_cache.get(file_path)
        if file_subs is None:
            file_subs = rg_run_json_submatches(file_path, search_patterns, config)
            rg_file_cache[file_path] = file_subs
        entry = file_subs.get(match.line_number)
        return entry if entry is not None else (match.text.encode("utf-8"), ())
    delim = b"\0" if getattr(config, "null_data", False) else b"\n"
    stdin_res = rg_run_json_submatches(
        "-", search_patterns, config, stdin_bytes=match.text.encode("utf-8") + delim
    )
    entry = stdin_res.get(1)
    return entry if entry is not None else (match.text.encode("utf-8"), ())


def _rg_pattern_matches_exact_span(
    cand_pat: str,
    line_bytes: bytes,
    byte_start: int,
    byte_end: int,
    config: Any,
) -> bool:
    import dataclasses

    delim = b"\0" if getattr(config, "null_data", False) else b"\n"
    sub_bytes = line_bytes[byte_start:byte_end]
    base_cfg = dataclasses.replace(config, replace_str=None)
    if config.fixed_strings or not any(tok in cand_pat for tok in ("^", "\\A", "\\b", "\\B")):
        probe_cfg = dataclasses.replace(base_cfg, line_regexp=True, word_regexp=False)
        res = rg_run_json_submatches("-", [cand_pat], probe_cfg, stdin_bytes=sub_bytes + delim)
        entry = res.get(1)
        return bool(
            entry is not None
            and any(int(s["start"]) == 0 and int(s["end"]) == len(sub_bytes) for s in entry[1])
        )

    if byte_start == 0:
        res = rg_run_json_submatches("-", [cand_pat], base_cfg, stdin_bytes=line_bytes + delim)
        entry = res.get(1)
        return bool(
            entry is not None
            and any(int(s["start"]) == 0 and int(s["end"]) == byte_end for s in entry[1])
        )

    prev_text = line_bytes[:byte_start].decode("utf-8", errors="replace")
    prev_char = prev_text[-1:]
    prefix = b"a" if (prev_char.isalnum() or prev_char == "_") else b" "
    probe_bytes = prefix + line_bytes[byte_start:] + delim
    res = rg_run_json_submatches("-", [cand_pat], base_cfg, stdin_bytes=probe_bytes)
    entry = res.get(1)
    expected_end = 1 + (byte_end - byte_start)
    return bool(
        entry is not None
        and any(int(s["start"]) == 1 and int(s["end"]) == expected_end for s in entry[1])
    )


def attribute_rg_submatch_pattern(
    match: Any,
    raw_line_bytes: bytes,
    sub: dict[str, Any],
    search_patterns: list[str],
    compiled_patterns: list[re.Pattern[str]],
    config: Any,
    *,
    per_pattern_spans: dict[tuple[int, int], set[tuple[int, int]]],
    lazy_rg_pattern_subs: dict[int, dict[int, tuple[bytes, tuple[dict[str, Any], ...]]]],
    exact_span_cache: dict[tuple[int, int, int, int], bool],
) -> tuple[int | None, str | None]:
    import dataclasses

    byte_start = int(sub["start"])
    byte_end = int(sub["end"])
    line_no = match.line_number
    single_base_cfg = dataclasses.replace(config, replace_str=None)

    for cand_idx, cand_pat in enumerate(search_patterns):
        if (line_no, cand_idx) in per_pattern_spans:
            if (byte_start, byte_end) in per_pattern_spans[(line_no, cand_idx)]:
                return cand_idx, cand_pat
        if not pattern_needs_rg_case_folding(cand_pat, match.text, config):
            char_start = len(raw_line_bytes[:byte_start].decode("utf-8", errors="replace"))
            char_end = len(raw_line_bytes[:byte_end].decode("utf-8", errors="replace"))
            cand_re = compiled_patterns[cand_idx]
            pm = cand_re.match(match.text, char_start)
            if pm is not None and pm.end() == char_end:
                return cand_idx, cand_pat
            pm_s = cand_re.search(match.text, char_start, char_end)
            if pm_s is not None and pm_s.start() == char_start and pm_s.end() == char_end:
                return cand_idx, cand_pat
            continue
        if cand_idx not in lazy_rg_pattern_subs:
            file_path = getattr(match, "file", "")
            if file_path and Path(file_path).is_file():
                lazy_rg_pattern_subs[cand_idx] = rg_run_json_submatches(
                    file_path, [cand_pat], single_base_cfg
                )
            else:
                lazy_rg_pattern_subs[cand_idx] = {}
        line_entry = lazy_rg_pattern_subs[cand_idx].get(line_no)
        if line_entry is not None and any(
            int(s["start"]) == byte_start and int(s["end"]) == byte_end for s in line_entry[1]
        ):
            return cand_idx, cand_pat
        cache_key = (cand_idx, line_no, byte_start, byte_end)
        matched = exact_span_cache.get(cache_key)
        if matched is None:
            matched = _rg_pattern_matches_exact_span(
                cand_pat, raw_line_bytes, byte_start, byte_end, config
            )
            exact_span_cache[cache_key] = matched
        if matched:
            return cand_idx, cand_pat
    return None, None
