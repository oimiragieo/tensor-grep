from __future__ import annotations

import re

_CAMEL_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_COMPOUND_IDENT_RE = re.compile(r"[A-Za-z0-9_]+(?:(?:\.|::|->|-)[A-Za-z0-9_]+)*")
_SEGMENT_SPLIT_RE = re.compile(r"(?:\.|::|->|-)+")
_SUB_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _split_camel_and_snake(segment: str) -> list[str]:
    normalized = _CAMEL_ACRONYM_RE.sub(r"\1 \2", segment)
    normalized = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", normalized)
    normalized = normalized.replace("_", " ")
    return [token.lower() for token in _SUB_TOKEN_RE.findall(normalized) if token]


def split_terms(text: str) -> list[str]:
    """Tokenize source text with identifier-aware sub-tokens and full exact identifiers.

    Splits ``camelCase``, ``PascalCase``, ``snake_case``, ``kebab-case``, dotted
    (``a.b.c``), and namespaced (``a::b::c`` / ``a->b``) identifiers into sub-terms
    while retaining exact compound/full identifier tokens when splitting expands them,
    so exact identifier queries score highest and sub-token queries still match.
    """
    terms: list[str] = []
    for raw in _COMPOUND_IDENT_RE.findall(text):
        full_lower = raw.lower()
        segments = [seg for seg in _SEGMENT_SPLIT_RE.split(raw) if seg]
        if len(segments) > 1:
            terms.append(full_lower)
            for seg in segments:
                seg_lower = seg.lower()
                sub_tokens = _split_camel_and_snake(seg)
                if not sub_tokens:
                    continue
                if len(sub_tokens) > 1 or sub_tokens[0] != seg_lower:
                    terms.append(seg_lower)
                terms.extend(sub_tokens)
        else:
            sub_tokens = _split_camel_and_snake(raw)
            if not sub_tokens:
                continue
            if len(sub_tokens) > 1 or sub_tokens[0] != full_lower:
                terms.append(full_lower)
            terms.extend(sub_tokens)
    return terms


def score_term_overlap(query_terms: list[str], text: str) -> int:
    haystack_terms = set(split_terms(text))
    return sum(1 for term in query_terms if term in haystack_terms)
