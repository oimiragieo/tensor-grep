"""Shared deduplicated <=4000-byte JSON compaction for render and blast-radius CLI commands."""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any

import typer

from tensor_grep.cli import detail_tier as _detail_tier

COMPACT_MAX_BYTES = 4000

_ENVELOPE_KEYS: frozenset[str] = frozenset({
    "version",
    "schema_version",
    "command",
    "routing_backend",
    "routing_reason",
    "sidecar_used",
    "partial",
    "partial_reason",
    "deadline_limit",
    "result_incomplete",
    "incomplete_reason",
    "not_found",
    "suggestions",
    "compact_truncated",
})

_SAFETY_AND_OMISSION_KEYS: frozenset[str] = frozenset({
    "context_consistency",
    "omissions",
    "omitted_sections",
    "rollback",
    "ask_user_before_editing",
    "confidence",
    "truncated",
})

_DIAGNOSTIC_OMIT_KEYS: frozenset[str] = frozenset({
    "coverage",
    "coverage_summary",
    "provider_agreement",
    "provider_status",
    "symbol_cache",
    "daemon_response_cache",
    "serve_cache",
    "graph_trust_summary",
    "ranking_quality",
    "raw_context_ref",
    "gpu_acceleration",
    "scan_remediation",
    "file_summaries",
    "imports",
    "related_paths",
    "file_matches",
    "test_matches",
    "import_graph_consumers",
    "rendered_caller_tree",
    "edit_plan_seed",
    "navigation_pack",
    "profile",
    "timings",
    "profiling",
    "candidate_symbols",
})

_RENDER_EXTRA_OMIT_KEYS: frozenset[str] = frozenset({
    "plan",
    "candidate_edit_targets",
    "edit_order",
})

_SECONDARY_TRIM_ORDER: tuple[str, ...] = (
    "caveat",
    "candidate_edit_targets",
    "resolution_gaps",
    "candidates",
    "alternative_targets",
    "related_call_sites",
    "dependency_grounding",
    "route_rationale",
    "ambiguity",
    "scan_limit",
    "central_files",
    "symbol_map",
    "validation_plan",
    "plan",
    "suggested_validation_commands",
    "validation_commands",
    "caller_tree",
    "affected_files",
    "callers",
    "sources",
    "source_budget",
    "symbols",
    "tests",
    "files",
)

_LIST_OMIT_ORDER: tuple[str, ...] = (
    "sources",
    "sections",
    "callers",
    "candidate_edit_targets",
    "symbols",
    "tests",
    "files",
    "definitions",
    "edit_order",
)

_BLAST_RADIUS_ROUTING_REASONS: frozenset[str] = frozenset({
    "symbol-blast-radius-render",
    "symbol-blast-radius-plan",
})

_ESSENTIAL_FALLBACK_KEYS: frozenset[str] = frozenset({
    "compact_truncated",
    "omissions",
    "omitted_sections",
    "result_incomplete",
    "incomplete_reason",
    "context_consistency",
    "rollback",
    "ask_user_before_editing",
    "confidence",
    "truncated",
    "version",
    "schema_version",
    "routing_backend",
    "routing_reason",
})

_CORE_CONSISTENCY_KEYS: frozenset[str] = frozenset({
    "primary_file",
    "primary_symbol",
    "truncated_by_compact",
    "primary_file_present",
    "primary_symbol_present",
    "rendered_context_includes_primary",
    "rendered_context_includes_primary_symbol",
    "render_matches_primary_target",
    "primary_symbol_truncated",
    "omitted_primary_reason",
    "confidence_downgraded",
})


def validate_compact_flags(compact: bool, *, json_output: bool, citations: bool = False) -> None:
    """Validate `--compact` flag combinations for CLI commands."""
    if compact and not json_output:
        raise typer.BadParameter("--compact requires --json.")
    if compact and citations:
        raise typer.BadParameter("--compact cannot be combined with --citations.")


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")


def _primary_keys_for_payload(payload: dict[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    reason = str(payload.get("routing_reason", ""))
    if reason == "symbol-blast-radius-plan":
        primary = frozenset({
            "symbol",
            "path",
            "definitions",
            "files",
            "tests",
            "symbols",
            "edit_order",
            "validation_commands",
            "blast_radius_score",
        })
        return primary, _DIAGNOSTIC_OMIT_KEYS
    if reason == "symbol-blast-radius-render":
        primary = frozenset({
            "symbol",
            "path",
            "definitions",
            "rendered_context",
            "sections",
            "token_estimate",
            "render_profile",
            "files",
            "tests",
            "blast_radius_score",
        })
        return primary, _DIAGNOSTIC_OMIT_KEYS | _RENDER_EXTRA_OMIT_KEYS
    # Default: context-render (including --render-profile focused)
    primary = frozenset({
        "query",
        "path",
        "rendered_context",
        "sections",
        "token_estimate",
        "render_profile",
        "source_budget",
        "files",
    })
    return primary, _DIAGNOSTIC_OMIT_KEYS | _RENDER_EXTRA_OMIT_KEYS


def _record_budget_omission(
    bounded: dict[str, Any], section: str, count: int, *, prefer_omissions: bool = False
) -> None:
    if count <= 0:
        return
    bounded["compact_truncated"] = True
    omitted_sections = bounded.get("omitted_sections")
    if not prefer_omissions and isinstance(omitted_sections, list):
        for entry in omitted_sections:
            if (
                isinstance(entry, dict)
                and entry.get("section") == section
                and entry.get("reason") == "compact_budget"
            ):
                entry["omitted_count"] = int(entry.get("omitted_count", 0)) + count
                return
        omitted_sections.append({
            "section": section,
            "omitted_count": count,
            "reason": "compact_budget",
        })
        return
    omissions = bounded.get("omissions")
    if isinstance(omissions, dict):
        compact_omitted = omissions.get("compact_omitted")
        merged = dict(compact_omitted) if isinstance(compact_omitted, dict) else {}
        is_new_section = section not in merged or int(merged.get(section, 0)) == 0
        merged[section] = int(merged.get(section, 0)) + count
        omissions["compact_omitted"] = merged
        if isinstance(omissions.get("omitted_count"), int) and not isinstance(
            omissions.get("omitted_count"), bool
        ):
            omissions["omitted_count"] += count
        else:
            omissions["omitted_count"] = sum(
                int(v) for v in merged.values() if isinstance(v, int) and not isinstance(v, bool)
            )
        if isinstance(omissions.get("omitted_section_count"), int) and not isinstance(
            omissions.get("omitted_section_count"), bool
        ):
            if is_new_section:
                omissions["omitted_section_count"] += 1
        else:
            omissions["omitted_section_count"] = len(merged)
        return
    bounded["omissions"] = {
        "compact_omitted": {section: count},
        "omitted_section_count": 1,
        "omitted_count": count,
    }


def _drop_key_with_omission(bounded: dict[str, Any], key: str) -> None:
    if key not in bounded:
        return
    val = bounded.pop(key)
    count = len(val) if isinstance(val, list) else 1
    if count > 0:
        _record_budget_omission(bounded, key, count)
    else:
        bounded["compact_truncated"] = True


def _downgrade_confidence_after_render_trim(
    bounded: dict[str, Any], *, both_missing: bool = False
) -> None:
    conf = bounded.get("confidence")
    if isinstance(conf, dict):
        conf["compact_confidence_downgraded"] = True
        overall = conf.get("overall")
        if (
            isinstance(overall, (int, float))
            and not isinstance(overall, bool)
            and math.isfinite(float(overall))
        ):
            conf["overall"] = round(min(float(overall), 0.55), 3)
        for key in ("level", "band"):
            val = conf.get(key)
            if isinstance(val, str):
                lowered = val.lower()
                if lowered == "high":
                    conf[key] = "low" if both_missing else "medium"
                elif lowered == "medium" and both_missing:
                    conf[key] = "low"
        reasons = conf.get("downgrade_reasons")
        if isinstance(reasons, list):
            reason = "primary context omitted by compact"
            if reason not in reasons:
                reasons.append(reason)
    elif isinstance(conf, str):
        lowered = conf.lower()
        if lowered == "high":
            bounded["confidence"] = "low" if both_missing else "medium"
        elif lowered == "medium" and both_missing:
            bounded["confidence"] = "low"
    elif (
        isinstance(conf, (int, float)) and not isinstance(conf, bool) and math.isfinite(float(conf))
    ):
        bounded["confidence"] = round(min(float(conf), 0.55), 3)


_HEADER_EQUALS_RE = re.compile(r"^===\s*(.+?)\s*===$")
_HEADER_FILE_RE = re.compile(r"^(?:#{1,6}\s*)?File:\s*(.+)$")
_HEADER_SOURCE_RE = re.compile(r"^(?:#{1,6}\s*)?Source:(?:\s*(.+))?$")
_HEADER_SUMMARY_RE = re.compile(r"^(?:#{1,6}\s*)?Summary:\s*$")
_HEADER_QUERY_RE = re.compile(r"^(?:#{1,6}\s*)?Query:\s*(.*)$")
_HEADER_TESTS_RE = re.compile(r"^(?:#{1,6}\s*)?Tests:\s*$")
_HEADER_CALLERS_RE = re.compile(r"^(?:#{1,6}\s*)?Callers(?:\s+for\b[^:]*)?:\s*$")
_HEADER_MD_RE = re.compile(r"^#{2,6}\s+(.+)$")
_HEADER_BRACKET_RE = re.compile(r"^\[([^\[\]\n]+)\]\s*$")
_LINE_PREFIX_FILE_RE = re.compile(
    r"^((?:[A-Za-z]:)?[^\s:|\[\]]+\.[A-Za-z0-9_]+):(\d+)(?:-\d+)?(?::|\s*\|\s*)(.*)$"
)
_LINES_OMITTED_RE = re.compile(r"#\s*\.\.\.\s*\d+\s+lines?\s+omitted\b", re.IGNORECASE)
_NON_FILE_HEADINGS: tuple[str, ...] = (
    "query",
    "tests",
    "callers",
    "summary",
    "overview",
    "coverage",
    "exclusions",
    "folders",
    "how to use",
    "central files",
    "entry points",
    "symbol map",
    "key snippets",
    "de-weighted",
)


def _clean_section_path(raw: str) -> str:
    cleaned = raw.strip().strip("`\"'")
    cleaned = re.sub(r"\s+\([^)]*\)$", "", cleaned)
    cleaned = re.sub(r":\d+(?:-\d+)?$", "", cleaned)
    cleaned = cleaned.replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _looks_like_file_header(text: str) -> bool:
    cleaned = _clean_section_path(text)
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if lowered.startswith(_NON_FILE_HEADINGS):
        return False
    return "/" in cleaned or "." in cleaned


def _header_matches_file(section_file: str, target_file: str) -> bool:
    norm_sec = _clean_section_path(section_file)
    norm_tgt = _clean_section_path(target_file)
    if not norm_sec or not norm_tgt:
        return False
    if norm_sec == norm_tgt or norm_sec.endswith("/" + norm_tgt):
        return True
    return "/" not in norm_sec and norm_tgt.endswith("/" + norm_sec)


def _source_contains_symbol(source_text: str, symbol: str) -> bool:
    if not source_text or not symbol:
        return False
    if re.match(r"^\w", symbol) and re.search(r"\w$", symbol):
        return re.search(rf"(?<!\w){re.escape(symbol)}(?!\w)", source_text) is not None
    return symbol in source_text


def _symbol_pos_in_text(source_text: str, symbol: str) -> int:
    if not source_text or not symbol:
        return -1
    if re.match(r"^\w", symbol) and re.search(r"\w$", symbol):
        match = re.search(rf"(?<!\w){re.escape(symbol)}(?!\w)", source_text)
        return match.start() if match is not None else -1
    return source_text.find(symbol)


def _parse_rendered_sections(rendered_str: str) -> list[dict[str, Any]]:
    if not rendered_str:
        return []
    sections: list[dict[str, Any]] = []
    active_file: str | None = None

    def _start_section(kind: str, file_path: str | None) -> dict[str, Any]:
        sec: dict[str, Any] = {
            "kind": kind,
            "file": file_path,
            "body_lines": [],
            "has_open_fence": False,
            "has_closed_fence": False,
            "in_fence": False,
            "is_trailing_ellipsis": False,
        }
        sections.append(sec)
        return sec

    current: dict[str, Any] | None = None
    lines = rendered_str.splitlines()
    prev_blank = False

    for idx, line in enumerate(lines):
        stripped = line.strip()
        is_last = idx == len(lines) - 1

        if current is not None and current["in_fence"]:
            if stripped.startswith("```"):
                current["in_fence"] = False
                current["has_closed_fence"] = True
            else:
                current["body_lines"].append(line)
            prev_blank = not stripped
            continue

        if stripped.startswith("```"):
            if current is None or current["kind"] in {
                "query",
                "tests",
                "callers",
                "summary",
                "meta",
            }:
                current = _start_section("source", active_file)
            elif current["kind"] == "file":
                current["kind"] = "source"
            current["in_fence"] = True
            current["has_open_fence"] = True
            prev_blank = False
            continue

        if is_last and stripped in {"...", "[truncated]"} and current is not None:
            if current["has_closed_fence"] or (prev_blank and current["body_lines"]):
                _start_section("ellipsis", None)["is_trailing_ellipsis"] = True
                break

        if m := _HEADER_QUERY_RE.match(stripped):
            active_file = None
            current = _start_section("query", None)
            if m.group(1):
                current["body_lines"].append(m.group(1))
            prev_blank = False
            continue

        if _HEADER_TESTS_RE.match(stripped):
            active_file = None
            current = _start_section("tests", None)
            prev_blank = False
            continue

        if _HEADER_CALLERS_RE.match(stripped):
            active_file = None
            current = _start_section("callers", None)
            prev_blank = False
            continue

        if m := _HEADER_EQUALS_RE.match(stripped):
            hdr_file = _clean_section_path(m.group(1))
            active_file = hdr_file or None
            current = _start_section("source", active_file)
            prev_blank = False
            continue

        if m := _HEADER_FILE_RE.match(stripped):
            hdr_file = _clean_section_path(m.group(1))
            active_file = hdr_file or None
            current = _start_section("file", active_file)
            prev_blank = False
            continue

        if _HEADER_SUMMARY_RE.match(stripped):
            current = _start_section("summary", active_file)
            prev_blank = False
            continue

        if m := _HEADER_SOURCE_RE.match(stripped):
            raw_target = (m.group(1) or "").strip()
            source_file: str | None = _clean_section_path(raw_target) if raw_target else active_file
            if source_file:
                active_file = source_file
            current = _start_section("source", source_file)
            prev_blank = False
            continue

        if m := _HEADER_MD_RE.match(stripped):
            heading = m.group(1).strip()
            if _looks_like_file_header(heading):
                hdr_file = _clean_section_path(heading)
                active_file = hdr_file
                current = _start_section("source", active_file)
            else:
                active_file = None
                current = _start_section("meta", None)
            prev_blank = False
            continue

        if m := _HEADER_BRACKET_RE.match(stripped):
            inner = m.group(1).strip()
            if _looks_like_file_header(inner):
                hdr_file = _clean_section_path(inner)
                active_file = hdr_file
                current = _start_section("source", active_file)
                prev_blank = False
                continue

        if (
            (current is None or current["kind"] not in {"query", "tests", "callers", "summary"})
            and not stripped.startswith("-")
            and (m := _LINE_PREFIX_FILE_RE.match(stripped))
        ):
            line_file = _clean_section_path(m.group(1))
            code_part = m.group(3)
            if (
                current is None
                or current["kind"] != "source"
                or not current["file"]
                or not _header_matches_file(current["file"], line_file)
            ):
                active_file = line_file
                current = _start_section("source", line_file)
            if code_part:
                current["body_lines"].append(code_part)
            prev_blank = False
            continue

        if not stripped:
            prev_blank = True
            if current is not None and current["body_lines"]:
                current["body_lines"].append("")
            continue

        prev_blank = False
        if current is None:
            current = _start_section("source", None)
        elif current["kind"] == "file":
            current["kind"] = "source"
        current["body_lines"].append(line)

    return sections


def _estimate_compact_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 3.5))


def _update_context_consistency_after_render_trim(bounded: dict[str, Any]) -> None:
    rendered = bounded.get("rendered_context")
    rendered_str = rendered if isinstance(rendered, str) else ""
    if "truncated" in bounded:
        bounded["truncated"] = True
    if "token_estimate" in bounded:
        bounded["token_estimate"] = _estimate_compact_tokens(rendered_str)

    cc = bounded.get("context_consistency")
    if not isinstance(cc, dict):
        return
    cc["truncated_by_compact"] = True
    sections = _parse_rendered_sections(rendered_str)
    content_sections = [s for s in sections if not s["is_trailing_ellipsis"]]

    raw_primary_file = cc.get("primary_file")
    primary_file = (
        raw_primary_file if isinstance(raw_primary_file, str) and raw_primary_file else ""
    )
    if primary_file:
        file_present = any(
            sec["kind"] in {"file", "summary", "source"}
            and isinstance(sec["file"], str)
            and _header_matches_file(sec["file"], primary_file)
            for sec in content_sections
        )
        cc["primary_file_present"] = file_present
        if "rendered_context_includes_primary" in cc:
            cc["rendered_context_includes_primary"] = file_present
    elif not rendered_str:
        if "primary_file_present" in cc:
            cc["primary_file_present"] = False
        if "rendered_context_includes_primary" in cc:
            cc["rendered_context_includes_primary"] = False

    raw_primary_symbol = cc.get("primary_symbol")
    primary_symbol = (
        raw_primary_symbol if isinstance(raw_primary_symbol, str) and raw_primary_symbol else ""
    )
    matching_source_sections: list[dict[str, Any]] = []
    if primary_symbol:
        for sec in content_sections:
            if sec["kind"] != "source":
                continue
            if primary_file and (
                not isinstance(sec["file"], str)
                or not _header_matches_file(sec["file"], primary_file)
            ):
                continue
            body_text = "\n".join(sec["body_lines"])
            if _source_contains_symbol(body_text, primary_symbol):
                matching_source_sections.append(sec)
        symbol_present = bool(matching_source_sections)
        cc["primary_symbol_present"] = symbol_present
        if "rendered_context_includes_primary_symbol" in cc:
            cc["rendered_context_includes_primary_symbol"] = symbol_present
    elif not rendered_str:
        if "primary_symbol_present" in cc:
            cc["primary_symbol_present"] = False
        if "rendered_context_includes_primary_symbol" in cc:
            cc["rendered_context_includes_primary_symbol"] = False

    if "render_matches_primary_target" in cc and (
        not rendered_str
        or (primary_file and cc.get("primary_file_present") is False)
        or (primary_symbol and cc.get("primary_symbol_present") is False)
    ):
        cc["render_matches_primary_target"] = False

    symbol_truncated_by_compact = False
    if rendered_str and primary_symbol and matching_source_sections:
        last_content = content_sections[-1] if content_sections else None
        has_trailing_ellipsis = bool(sections and sections[-1]["is_trailing_ellipsis"])
        for sec in matching_source_sections:
            body_text = "\n".join(sec["body_lines"]).rstrip()
            sym_idx = _symbol_pos_in_text(body_text, primary_symbol)
            after_sym = body_text[sym_idx:] if sym_idx >= 0 else body_text
            if "[truncated]" in after_sym.lower() or _LINES_OMITTED_RE.search(after_sym):
                symbol_truncated_by_compact = True
                break
            if sec["has_open_fence"] and not sec["has_closed_fence"]:
                if body_text.endswith(("...", "[truncated]")) or (
                    sec is last_content and has_trailing_ellipsis
                ):
                    symbol_truncated_by_compact = True
                    break
            elif (
                sec is last_content
                and not sec["has_closed_fence"]
                and not has_trailing_ellipsis
                and body_text.endswith(("...", "[truncated]"))
            ):
                symbol_truncated_by_compact = True
                break
    if symbol_truncated_by_compact and "primary_symbol_truncated" in cc:
        cc["primary_symbol_truncated"] = True

    if "omitted_primary_reason" in cc:
        if not rendered_str:
            cc["omitted_primary_reason"] = (
                cc.get("omitted_primary_reason") or "rendered_context omitted by compact"
            )
        elif primary_file and cc.get("primary_file_present") is False:
            cc["omitted_primary_reason"] = (
                "primary file metadata was selected but omitted from rendered_context by compact"
            )
        elif primary_symbol and cc.get("primary_symbol_present") is False:
            cc["omitted_primary_reason"] = "primary_symbol_omitted_from_rendered_context"
        elif cc.get("primary_symbol_truncated") is True:
            cc["omitted_primary_reason"] = (
                cc.get("omitted_primary_reason") or "primary_symbol_truncated_by_compact"
            )

    if (
        not rendered_str
        or cc.get("primary_file_present") is False
        or cc.get("primary_symbol_present") is False
        or cc.get("primary_symbol_truncated") is True
    ):
        cc["confidence_downgraded"] = True
        _downgrade_confidence_after_render_trim(
            bounded,
            both_missing=(
                (not rendered_str)
                or (
                    cc.get("primary_file_present") is False
                    and cc.get("primary_symbol_present") is False
                )
            ),
        )


def _shrink_rendered_context(bounded: dict[str, Any], max_bytes: int) -> bool:
    val = bounded.get("rendered_context")
    if not isinstance(val, str) or not val:
        return False
    orig_cc = copy.deepcopy(bounded.get("context_consistency"))
    orig_conf = copy.deepcopy(bounded.get("confidence"))
    orig_truncated = bounded.get("truncated")
    orig_token_estimate = bounded.get("token_estimate")

    def _restore_render_meta() -> None:
        if orig_cc is not None:
            bounded["context_consistency"] = copy.deepcopy(orig_cc)
        if orig_conf is not None:
            bounded["confidence"] = copy.deepcopy(orig_conf)
        if "truncated" in bounded:
            bounded["truncated"] = orig_truncated
        if "token_estimate" in bounded:
            bounded["token_estimate"] = orig_token_estimate

    target_str = val
    sections = val.split("\n\n")
    if len(sections) > 1:
        for keep in range(len(sections) - 1, 0, -1):
            _restore_render_meta()
            bounded["rendered_context"] = "\n\n".join(sections[:keep]) + "\n\n..."
            _update_context_consistency_after_render_trim(bounded)
            if len(_json_bytes(bounded)) <= max_bytes:
                return True
        target_str = sections[0]
    lo, hi = 0, len(target_str)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = target_str[:mid] + ("..." if mid < len(target_str) else "")
        _restore_render_meta()
        bounded["rendered_context"] = candidate
        _update_context_consistency_after_render_trim(bounded)
        if len(_json_bytes(bounded)) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    _restore_render_meta()
    bounded["rendered_context"] = best
    _update_context_consistency_after_render_trim(bounded)
    return len(_json_bytes(bounded)) <= max_bytes


def _truncate_str_field(obj: dict[str, Any], key: str, max_bytes: int) -> None:
    val = obj.get(key)
    if not isinstance(val, str) or not val:
        return
    lo, hi = 0, len(val)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        obj[key] = val[:mid] + ("..." if mid < len(val) else "")
        if len(_json_bytes(obj)) <= max_bytes:
            best = obj[key]
            lo = mid + 1
        else:
            hi = mid - 1
    obj[key] = best


def _shrink_extreme_fallback(minimal: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    if len(_json_bytes(minimal)) <= max_bytes:
        return minimal

    for key in sorted(
        (k for k in minimal if k not in _ESSENTIAL_FALLBACK_KEYS),
        key=lambda k: len(json.dumps(minimal[k], ensure_ascii=True)),
        reverse=True,
    ):
        minimal.pop(key, None)
        if len(_json_bytes(minimal)) <= max_bytes:
            return minimal

    if isinstance(minimal.get("omitted_sections"), list):
        omitted_list = minimal["omitted_sections"]
        popped_sections = 0
        popped_items = 0
        while omitted_list and len(_json_bytes(minimal)) > max_bytes:
            removed_entry = omitted_list.pop()
            popped_sections += 1
            if isinstance(removed_entry, dict):
                raw_cnt = removed_entry.get("omitted_count", 1)
                popped_items += (
                    raw_cnt if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) else 1
                )
            else:
                popped_items += 1
        if popped_sections > 0:
            existing_omissions = minimal.get("omissions")
            if isinstance(existing_omissions, dict):
                raw_count = existing_omissions.get("omitted_count")
                existing_count = (
                    raw_count
                    if isinstance(raw_count, int) and not isinstance(raw_count, bool)
                    else 0
                )
                raw_section_count = existing_omissions.get("omitted_section_count")
                existing_section_count = (
                    raw_section_count
                    if isinstance(raw_section_count, int)
                    and not isinstance(raw_section_count, bool)
                    else 0
                )
                existing_omissions["omitted_count"] = max(existing_count, popped_items)
                existing_omissions["omitted_section_count"] = max(
                    existing_section_count, popped_sections
                )
            elif "omissions" not in minimal:
                minimal["omissions"] = {
                    "omitted_section_count": popped_sections,
                    "omitted_count": popped_items,
                }
    if len(_json_bytes(minimal)) <= max_bytes:
        return minimal

    ask = minimal.get("ask_user_before_editing")
    if isinstance(ask, dict):
        compact_ask: dict[str, Any] = {"required": bool(ask.get("required"))}
        raw_reason = ask.get("reason")
        if isinstance(raw_reason, str) and raw_reason.strip():
            compact_ask["reason"] = raw_reason.strip()[:160]
        else:
            raw_reasons = ask.get("reasons")
            if (
                isinstance(raw_reasons, list)
                and raw_reasons
                and isinstance(raw_reasons[0], str)
                and raw_reasons[0].strip()
            ):
                compact_ask["reason"] = raw_reasons[0].strip()[:160]
        minimal["ask_user_before_editing"] = compact_ask
        if len(_json_bytes(minimal)) <= max_bytes:
            return minimal

    conf = minimal.get("confidence")
    if isinstance(conf, dict):
        for subkey in sorted(
            (k for k in conf if k not in {"overall", "level", "compact_confidence_downgraded"}),
            key=lambda k: len(json.dumps(conf[k], ensure_ascii=True)),
            reverse=True,
        ):
            conf.pop(subkey, None)
            if len(_json_bytes(minimal)) <= max_bytes:
                return minimal

    omissions = minimal.get("omissions")
    if isinstance(omissions, dict):
        compact_omitted = omissions.get("compact_omitted")
        if isinstance(compact_omitted, dict):
            for subkey in sorted(
                compact_omitted,
                key=lambda k: len(json.dumps(compact_omitted[k], ensure_ascii=True)),
                reverse=True,
            ):
                compact_omitted.pop(subkey, None)
                if len(_json_bytes(minimal)) <= max_bytes:
                    return minimal
        for subkey in sorted(
            (k for k in omissions if k not in {"omitted_count", "omitted_section_count"}),
            key=lambda k: len(json.dumps(omissions[k], ensure_ascii=True)),
            reverse=True,
        ):
            omissions.pop(subkey, None)
            if len(_json_bytes(minimal)) <= max_bytes:
                return minimal

    cc = minimal.get("context_consistency")
    if isinstance(cc, dict):
        for subkey in sorted(
            (k for k in cc if k not in _CORE_CONSISTENCY_KEYS),
            key=lambda k: len(json.dumps(cc[k], ensure_ascii=True)),
            reverse=True,
        ):
            cc.pop(subkey, None)
            if len(_json_bytes(minimal)) <= max_bytes:
                return minimal

    rollback = minimal.get("rollback")
    if isinstance(rollback, dict):
        for subkey in sorted(
            rollback,
            key=lambda k: len(json.dumps(rollback[k], ensure_ascii=True)),
            reverse=True,
        ):
            rollback.pop(subkey, None)
            if len(_json_bytes(minimal)) <= max_bytes:
                return minimal
    elif isinstance(rollback, str):
        _truncate_str_field(minimal, "rollback", max_bytes)
        if len(_json_bytes(minimal)) <= max_bytes:
            return minimal

    for key in (
        "incomplete_reason",
        "routing_reason",
        "routing_backend",
        "version",
        "schema_version",
    ):
        if len(_json_bytes(minimal)) <= max_bytes:
            return minimal
        _truncate_str_field(minimal, key, max_bytes)

    if isinstance(minimal.get("ask_user_before_editing"), dict):
        minimal["ask_user_before_editing"].pop("reason", None)
        if len(_json_bytes(minimal)) <= max_bytes:
            return minimal

    protected_last = {"compact_truncated", "ask_user_before_editing", "truncated", "omissions"}
    for key in sorted(
        (k for k in minimal if k not in protected_last),
        key=lambda k: len(json.dumps(minimal[k], ensure_ascii=True)),
        reverse=True,
    ):
        if len(_json_bytes(minimal)) <= max_bytes:
            return minimal
        minimal.pop(key, None)

    for key in sorted(
        (k for k in minimal if k != "compact_truncated"),
        key=lambda k: len(json.dumps(minimal[k], ensure_ascii=True)),
        reverse=True,
    ):
        if len(_json_bytes(minimal)) <= max_bytes:
            return minimal
        minimal.pop(key, None)
    return minimal


def compact_payload_for_cli(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a deduplicated, <=4000-byte JSON-serializable copy of `payload`."""
    primary_keys, omit_keys = _primary_keys_for_payload(payload)
    protected = _ENVELOPE_KEYS | _SAFETY_AND_OMISSION_KEYS | primary_keys
    effective_omit = omit_keys - protected

    bounded: dict[str, Any] = {}
    omitted_diagnostics: list[tuple[str, int]] = []
    trimmed = False
    for key, value in payload.items():
        if key in effective_omit:
            trimmed = True
            count = len(value) if isinstance(value, list) else 1
            if count > 0:
                omitted_diagnostics.append((key, count))
            continue
        bounded[key] = copy.deepcopy(value)

    for key, count in omitted_diagnostics:
        _record_budget_omission(bounded, key, count, prefer_omissions=True)

    gaps = bounded.get("resolution_gaps")
    if isinstance(gaps, list) and len(gaps) > 10:
        bounded["resolution_gaps_truncated_count"] = len(gaps) - 10
        bounded["resolution_gaps"] = gaps[:10]
        trimmed = True

    if trimmed:
        bounded["compact_truncated"] = True

    if len(_json_bytes(bounded)) <= COMPACT_MAX_BYTES:
        return bounded

    # 1. Drop secondary keys before touching primary deliverables.
    for key in _SECONDARY_TRIM_ORDER:
        if key in bounded and key not in (_ENVELOPE_KEYS | _SAFETY_AND_OMISSION_KEYS):
            if key in primary_keys:
                continue
            _drop_key_with_omission(bounded, key)
            if len(_json_bytes(bounded)) <= COMPACT_MAX_BYTES:
                return bounded

    # 2. Drop any remaining non-protected keys largest-first.
    for key in sorted(
        (k for k in bounded if k not in protected),
        key=lambda k: len(json.dumps(bounded[k], ensure_ascii=True)),
        reverse=True,
    ):
        _drop_key_with_omission(bounded, key)
        if len(_json_bytes(bounded)) <= COMPACT_MAX_BYTES:
            return bounded

    # 3. Ensure non-rendered_context fields leave room for rendered_context when present.
    has_rendered_context = isinstance(bounded.get("rendered_context"), str) and bool(
        bounded.get("rendered_context")
    )
    reserved_render_bytes = 512 if has_rendered_context else 0

    def _over_budget() -> bool:
        if has_rendered_context:
            probe = dict(bounded)
            probe["rendered_context"] = "..."
            return len(_json_bytes(probe)) + reserved_render_bytes > COMPACT_MAX_BYTES
        return len(_json_bytes(bounded)) > COMPACT_MAX_BYTES

    # 4. Whole-entry omission on list-valued deliverables (never slice inside objects).
    # Keep at least 1 definition/file/test entry while trimming larger lists first.
    for key in _LIST_OMIT_ORDER:
        val = bounded.get(key)
        if isinstance(val, list) and val:
            min_keep = 1 if key in {"definitions", "files", "tests", "edit_order"} else 0
            removed = 0
            while len(val) > min_keep and _over_budget():
                val.pop()
                removed += 1
            if removed:
                _record_budget_omission(bounded, key, removed)
            if len(_json_bytes(bounded)) <= COMPACT_MAX_BYTES:
                return bounded

    # 5. Shrink rendered_context string if present, preserving structured fields.
    bounded["compact_truncated"] = True
    if has_rendered_context and _shrink_rendered_context(bounded, COMPACT_MAX_BYTES):
        return bounded

    # 6. Drop whole primary structured objects (excluding envelope/safety/omissions) if needed.
    # Shed `edit_order` last so blast-radius-plan preserves the ordered edit plan whenever possible.
    _drop_order = (
        *[k for k in _LIST_OMIT_ORDER if k != "edit_order"],
        "plan",
        "source_budget",
        "edit_order",
    )
    for key in _drop_order:
        if key in bounded and key not in (_ENVELOPE_KEYS | _SAFETY_AND_OMISSION_KEYS):
            _drop_key_with_omission(bounded, key)
            if len(_json_bytes(bounded)) <= COMPACT_MAX_BYTES:
                return bounded

    # 7. Extreme fallback: preserve mandatory envelope, safety, and bounded omission summary.
    minimal: dict[str, Any] = {
        k: bounded[k] for k in (_ENVELOPE_KEYS | _SAFETY_AND_OMISSION_KEYS) if k in bounded
    }
    minimal["compact_truncated"] = True
    if has_rendered_context:
        _update_context_consistency_after_render_trim(minimal)
    return _shrink_extreme_fallback(minimal, COMPACT_MAX_BYTES)


def dump_compact_json(payload: dict[str, Any]) -> str:
    """Compact `payload` and serialize as single-line UTF-8-bounded JSON."""
    return _json_bytes(compact_payload_for_cli(payload)).decode("utf-8")


def dump_render(payload: dict[str, Any], compact: bool = False) -> str:
    """Serialize `context-render` JSON, compacting to <=4000 bytes when `compact=True`."""
    return dump_context_render_json(payload, compact=compact)


def dump_cmd(payload: dict[str, Any], detail: str, result_key: str) -> str:
    """Serialize symbol or blast-radius-plan/render JSON honoring `--detail` / `--compact`."""
    return dump_symbol_or_command_json(payload, detail=detail, result_key=result_key)


def dump_context_render_json(payload: dict[str, Any], *, compact: bool = False) -> str:
    """Serialize `context-render` JSON, compacting to <=4000 bytes when `compact=True`."""
    if compact:
        return dump_compact_json(payload)
    if payload.get("render_profile") == "llm":
        return json.dumps(payload, separators=(",", ":"))
    return json.dumps(payload, indent=2)


def dump_symbol_or_command_json(payload: dict[str, Any], *, detail: str, result_key: str) -> str:
    """Serialize symbol or blast-radius-plan/render JSON honoring `--detail` / `--compact`."""
    if detail == "compact":
        if payload.get("routing_reason") in _BLAST_RADIUS_ROUTING_REASONS:
            return dump_compact_json(payload)
        from tensor_grep.cli.symbol_compact import trim_symbol_compact_payload

        payload = trim_symbol_compact_payload(payload, result_key=result_key)
    return _detail_tier.dump_detail_json(payload, detail)
