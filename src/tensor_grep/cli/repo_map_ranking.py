"""Order-only production filename preferences shared by context and edit planning."""

import re
from pathlib import Path
from typing import Any

_FILENAME_CAMEL_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z]|\b)")


def _split_filename_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in re.findall(r"[A-Za-z0-9]+", text):
        parts = _FILENAME_CAMEL_RE.findall(raw)
        if parts:
            tokens.extend(part.lower() for part in parts)
        else:
            tokens.append(raw.lower())
    return tokens


def _symbol_span_length(symbol: dict[str, Any]) -> int:
    line = int(symbol.get("line", symbol.get("start_line", 0)) or 0)
    start_line = int(symbol.get("start_line", line) or line)
    end_line = int(symbol.get("end_line", start_line) or start_line)
    return max(1, end_line - start_line + 1)


def _symbol_rank_key(symbol: dict[str, Any]) -> tuple[int, int, int, int, int, int, str, int, str]:
    if bool(symbol.get("exact_query_match")):
        query_match_rank = 0
    elif bool(symbol.get("bridge_query_match")):
        query_match_rank = 1
    elif bool(symbol.get("covered_query_match")):
        query_match_rank = 2
    else:
        query_match_rank = 3
    return (
        0 if query_match_rank < 2 else (1 if symbol.get("filename_phrase_match") else 2),
        query_match_rank,
        1 if symbol.get("kind") in {"constant", "module"} else 0,
        -int(symbol.get("score", 0)),
        0 if str(symbol.get("kind")) == "function" else 1,
        -_symbol_span_length(symbol),
        str(symbol.get("file")),
        int(symbol.get("line", 0)),
        str(symbol.get("name")),
    )


def _filename_phrase_matches(path: str, query: str) -> bool:
    stem_terms = _split_filename_tokens(Path(path).stem)
    query_terms = _split_filename_tokens(query)
    count = len(stem_terms)
    return count >= 2 and any(
        query_terms[index : index + count] == stem_terms
        for index in range(len(query_terms) - count + 1)
    )


def _promote_filename_phrase(
    scored_files: list[tuple[int, str]],
    scored_symbols: list[dict[str, Any]],
    *,
    payload: dict[str, Any],
    query: str,
    query_language_hints: list[str],
    deweighted_trees: dict[str, dict[str, Any]],
    file_reasons: dict[str, list[str]],
) -> None:
    """Stably move one eligible winner and its symbols without changing any scores.

    Inputs already have the normal score/path order. Symbol intent suppresses this
    preference entirely; classified vendor/generated/test files remain ineligible.
    """
    from tensor_grep.cli import repo_map
    from tensor_grep.cli.orient_capsule import _STRONG0_VENDOR_DIR_NAMES, _TOOL_CONFIG_DIR_NAMES

    if any(
        item.get("exact_query_match") or item.get("bridge_query_match") for item in scored_symbols
    ):
        return
    root = repo_map._repo_map_root_dir(payload)
    for index, (_, path) in enumerate(scored_files):
        candidate = Path(path)
        if not _filename_phrase_matches(path, query):
            continue
        if (
            not candidate.is_relative_to(root)
            or repo_map._is_test_file(candidate)
            or repo_map._path_has_vendor_component(candidate, root)
            or any(
                part.lower() in _STRONG0_VENDOR_DIR_NAMES | _TOOL_CONFIG_DIR_NAMES
                for part in candidate.relative_to(root).parts[:-1]
            )
            or repo_map._target_language_for_path(path) is None
            or any(candidate.is_relative_to(tree_root) for tree_root in deweighted_trees)
            or (
                query_language_hints
                and not repo_map._path_matches_query_language_hints(path, query_language_hints)
            )
        ):
            continue
        scored_files.insert(0, scored_files.pop(index))
        repo_map._append_reason(file_reasons, path, "filename-phrase")
        winners = [item for item in scored_symbols if str(item.get("file")) == path]
        for item in winners:
            item["filename_phrase_match"] = True
        scored_symbols[:] = winners + [
            item for item in scored_symbols if str(item.get("file")) != path
        ]
        return


def promote_exact_declaration_files(
    scored_files: list[tuple[int, str]],
    scored_symbols: list[dict[str, Any]],
    file_reasons: dict[str, list[str]],
) -> None:
    """Promote files with exact-query symbol declarations to the front of `scored_files`."""
    best_exact_score: dict[str, int] = {}
    for sym in scored_symbols:
        if not sym.get("exact_query_match"):
            continue
        path = str(sym.get("file", ""))
        if not path:
            continue
        reasons = file_reasons.get(path, ())
        if "vendored-deweighted" in reasons or "deweighted" in reasons:
            continue
        lower_parts = {p.lower() for p in Path(path).parts[:-1]}
        if lower_parts & {
            "third_party",
            "vendor",
            "node_modules",
            ".venv",
            "venv",
            "dist",
            "build",
        }:
            continue
        score = int(sym.get("score", 0))
        if path not in best_exact_score or score > best_exact_score[path]:
            best_exact_score[path] = score
    if not best_exact_score:
        return
    exact_indexed: list[tuple[int, int, tuple[int, str]]] = []
    rest: list[tuple[int, str]] = []
    for idx, entry in enumerate(scored_files):
        path = entry[1]
        if path in best_exact_score:
            exact_indexed.append((-best_exact_score[path], idx, entry))
        else:
            rest.append(entry)
    exact_indexed.sort(key=lambda item: (item[0], item[1]))
    for _, _, (_, path) in exact_indexed:
        reasons = file_reasons.setdefault(path, [])
        if "exact-declaration" not in reasons:
            reasons.append("exact-declaration")
    scored_files[:] = [entry for _, _, entry in exact_indexed] + rest
