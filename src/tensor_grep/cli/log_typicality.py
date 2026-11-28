"""Lightweight 4D PRDC-inspired local log typicality scorer.

Computes 4D statistical and structural features per log line completely offline
with zero network calls or external model weights, then evaluates bounded k-NN
prototype precision and density typicality in the 4D feature space (inspired by
K^4, arXiv:2507.20051, and PRDC precision/density geometry) using <= 64
deterministic cluster prototypes. It does not compute independent PRDC recall or
coverage metrics or claim full K^4 model/embedding equivalence.
"""

from __future__ import annotations

import math
import re
import zlib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+")
_VAR_INLINE_RE = re.compile(
    r"\b(?:0x[0-9a-fA-F]+|[0-9a-fA-F]{8,}|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?|[0-9]+(?:\.[0-9]+)*)\b"
)
_QUOTED_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
_NON_ALNUM_SPACE_RE = re.compile(r"[^A-Za-z0-9\s]")

DEFAULT_TYPICALITY_THRESHOLD = 0.55
MAX_LINE_CHARS = 2048
_MAX_PROTOTYPES = 32
_MAX_PROTOTYPE_BUCKETS = 2048
_MAX_TOKEN_VOCAB = 16_384
_OVERFLOW_TOKEN_BUCKETS = 1024
_MAX_TEMPLATE_BUCKETS = 4096
_OVERFLOW_TEMPLATE_BUCKETS = 1024
_MAX_PRDC_CACHE = 4096
_MIN_LINES_FOR_TYPICALITY = 4

# Precomputed c * log2(c) table up to MAX_LINE_CHARS for allocation-free entropy.
_CLOG2_TABLE: tuple[float, ...] = (0.0, *(c * math.log2(c) for c in range(1, MAX_LINE_CHARS + 1)))


@dataclass(frozen=True)
class LineTypicalityScore:
    """Per-line 4D PRDC-inspired typicality score and feature breakdown."""

    line: int
    anomaly_score: float
    typicality: float
    is_anomaly: bool
    precision_hit: bool
    density: float
    knn_distance: float
    features: dict[str, float]
    text: str

    def to_dict(self, *, max_chars: int = 512) -> dict[str, Any]:
        clipped = self.text
        if max_chars > 0 and len(clipped) > max_chars:
            clipped = clipped[: max_chars - 3] + "..."
        return {
            "line": self.line,
            "anomaly_score": self.anomaly_score,
            "typicality": self.typicality,
            "precision_hit": self.precision_hit,
            "density": self.density,
            "knn_distance": self.knn_distance,
            "features": self.features,
            "text": clipped,
        }


@dataclass(frozen=True)
class LogTypicalityReport:
    """Batch typicality scoring result over a sequence of log lines."""

    scores: tuple[LineTypicalityScore, ...]
    anomalies: tuple[LineTypicalityScore, ...]
    threshold: float
    total_lines: int
    prototype_count: int


def _validate_threshold(threshold: float) -> float:
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not (0.0 <= threshold <= 1.0)
    ):
        raise ValueError(f"threshold must be a finite float in [0.0, 1.0], got {threshold!r}")
    return float(threshold)


def _shannon_entropy(text: str) -> float:
    n = len(text)
    if n <= 1:
        return 0.0
    counts = Counter(text)
    log2_n = math.log2(n)
    clog2 = _CLOG2_TABLE
    acc = 0.0
    for c in sorted(counts.values()):
        acc += clog2[c] if c < len(clog2) else c * math.log2(c)
    return log2_n - acc / n


def _overflow_bucket(prefix: str, text: str, mod: int) -> str:
    return f"{prefix}{zlib.crc32(text.encode('utf-8', errors='replace')) % mod}"


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def _weighted_median(values: Sequence[float], weights: Sequence[int]) -> float:
    if not values:
        return 0.0
    pairs = sorted(zip(values, weights, strict=True), key=lambda item: item[0])
    total_w = sum(w for _, w in pairs)
    if total_w <= 0:
        return _median(values)
    half = total_w / 2.0
    acc = 0.0
    for val, w in pairs:
        acc += w
        if acc >= half:
            return val
    return pairs[-1][0]


def _robust_z_columns(
    vectors: list[tuple[float, float, float, float]],
) -> list[tuple[float, float, float, float]]:
    n = len(vectors)
    if n == 0:
        return []
    medians: list[float] = []
    scales: list[float] = []
    for dim in range(4):
        col = [v[dim] for v in vectors]
        med = _median(col)
        abs_dev = [abs(x - med) for x in col]
        mad = _median(abs_dev) * 1.4826
        mean = sum(col) / n
        var = sum((x - mean) ** 2 for x in col) / n
        std = math.sqrt(var)
        scale = max(mad, std * 0.35, 0.05)
        medians.append(med)
        scales.append(scale)

    standardized: list[tuple[float, float, float, float]] = []
    m0, m1, m2, m3 = medians
    s0, s1, s2, s3 = scales
    for f0, f1, f2, f3 in vectors:
        z0 = max(-12.0, min(12.0, (f0 - m0) / s0))
        z1 = max(-12.0, min(12.0, (f1 - m1) / s1))
        z2 = max(-12.0, min(12.0, (f2 - m2) / s2))
        z3 = max(-12.0, min(12.0, (f3 - m3) / s3))
        standardized.append((z0, z1, z2, z3))
    return standardized


def _build_prototypes(
    z_vectors: list[tuple[float, float, float, float]],
) -> list[tuple[float, float, float, float, int]]:
    """Quantize 4D vectors into <= _MAX_PROTOTYPES weighted cluster representatives."""
    buckets: dict[tuple[int, int, int, int], list[Any]] = {}
    for v in z_vectors:
        key = (round(v[0] * 5.0), round(v[1] * 5.0), round(v[2] * 5.0), round(v[3] * 5.0))
        entry = buckets.get(key)
        if entry is None:
            if len(buckets) >= _MAX_PROTOTYPE_BUCKETS:
                # Coarsen bucket key once fine-grained budget is full so memory stays O(1).
                key = (round(v[0] * 2.0), round(v[1] * 2.0), round(v[2] * 2.0), round(v[3] * 2.0))
                entry = buckets.get(key)
                if entry is None:
                    continue
            if entry is None:
                buckets[key] = [v[0], v[1], v[2], v[3], 1]
                continue
        entry[0] += v[0]
        entry[1] += v[1]
        entry[2] += v[2]
        entry[3] += v[3]
        entry[4] += 1

    protos: list[tuple[float, float, float, float, int]] = []
    for sx, sy, sz, sw, count in buckets.values():
        inv = 1.0 / count
        protos.append((sx * inv, sy * inv, sz * inv, sw * inv, count))

    if len(protos) <= _MAX_PROTOTYPES:
        protos.sort(key=lambda p: (-p[4], p[0], p[1], p[2], p[3]))
        return protos

    # Keep the highest-weight normal clusters + deterministic stratified tail samples.
    protos.sort(key=lambda p: (-p[4], p[0], p[1], p[2], p[3]))
    head_keep = _MAX_PROTOTYPES // 2
    head = protos[:head_keep]
    tail = protos[head_keep:]
    rem = _MAX_PROTOTYPES - head_keep
    step = len(tail) / rem
    sampled = [tail[int(i * step)] for i in range(rem)]
    return head + sampled


def _weighted_knn_distance(
    point: tuple[float, float, float, float],
    protos: list[tuple[float, float, float, float, int]],
    k: int,
    *,
    exclude_self: bool = False,
) -> float:
    x0, x1, x2, x3 = point
    dists: list[tuple[float, int]] = []
    for p0, p1, p2, p3, w in protos:
        d2 = (x0 - p0) ** 2 + (x1 - p1) ** 2 + (x2 - p2) ** 2 + (x3 - p3) ** 2
        dists.append((d2, w))
    dists.sort()

    seen = 0
    target = k + (1 if exclude_self else 0)
    kth_d2 = dists[-1][0] if dists else 0.0
    for d2, weight in dists:
        seen += weight
        kth_d2 = d2
        if seen >= target:
            break
    return math.sqrt(kth_d2)


def score_log_typicality(
    lines: Sequence[str],
    *,
    threshold: float = DEFAULT_TYPICALITY_THRESHOLD,
) -> LogTypicalityReport:
    """Score log lines using 4D statistical/structural features and bounded PRDC-inspired typicality."""
    validated_threshold = _validate_threshold(threshold)
    n = len(lines)
    if n == 0:
        return LogTypicalityReport(
            scores=(),
            anomalies=(),
            threshold=validated_threshold,
            total_lines=0,
            prototype_count=0,
        )

    clipped_lines: list[str] = []
    line_token_counts: list[int] = []
    line_uniq_tok_keys: list[tuple[str, ...]] = []
    line_tpl_keys: list[str] = []
    line_raw_lens: list[int] = []
    token_df: dict[str, int] = {}
    template_df: dict[str, int] = {}
    quote_sub = _QUOTED_RE.sub
    token_findall = _TOKEN_RE.findall
    var_sub = _VAR_INLINE_RE.sub

    for raw_line in lines:
        stripped = raw_line.rstrip("\r\n")
        line_raw_lens.append(len(stripped))
        analysis_line = stripped[:MAX_LINE_CHARS] if len(stripped) > MAX_LINE_CHARS else stripped
        clipped_lines.append(analysis_line)
        if not analysis_line:
            line_token_counts.append(0)
            line_uniq_tok_keys.append(())
            line_tpl_keys.append("")
            template_df[""] = template_df.get("", 0) + 1
            continue

        masked = (
            quote_sub('"$', analysis_line)
            if ('"' in analysis_line or "'" in analysis_line)
            else analysis_line
        )
        masked_lower = masked.lower()
        lower_toks = token_findall(masked_lower)
        line_token_counts.append(len(lower_toks))

        uniq_toks = sorted(set(lower_toks))
        if len(token_df) < _MAX_TOKEN_VOCAB:
            for tok in uniq_toks:
                token_df[tok] = token_df.get(tok, 0) + 1
            line_uniq_tok_keys.append(tuple(uniq_toks))
        else:
            bounded_keys: list[str] = []
            seen_b: set[str] = set()
            for tok in uniq_toks:
                tkey = (
                    tok
                    if tok in token_df
                    else _overflow_bucket("__tovf_", tok, _OVERFLOW_TOKEN_BUCKETS)
                )
                if tkey not in seen_b:
                    seen_b.add(tkey)
                    bounded_keys.append(tkey)
                    token_df[tkey] = token_df.get(tkey, 0) + 1
            bounded_keys.sort()
            line_uniq_tok_keys.append(tuple(bounded_keys))

        tpl = var_sub("#", masked_lower)[:256]
        if tpl not in template_df and len(template_df) >= _MAX_TEMPLATE_BUCKETS:
            tpl = _overflow_bucket("__povf_", tpl, _OVERFLOW_TEMPLATE_BUCKETS)
        line_tpl_keys.append(tpl)
        template_df[tpl] = template_df.get(tpl, 0) + 1

    log_denom = max(1.0, math.log(n + 1.0))
    token_idf_map = {
        tkey: (math.log((n + 1.0) / (df + 1.0)) / log_denom, df == 1)
        for tkey, df in sorted(token_df.items())
    }
    tpl_idf_map = {
        tpl_key: math.log((n + 1.0) / (df + 1.0)) / log_denom
        for tpl_key, df in sorted(template_df.items())
    }
    raw_features: list[tuple[float, float, float, float]] = []
    rare_scores: list[tuple[float, float]] = []
    clog2 = _CLOG2_TABLE
    clog2_len = len(clog2)
    log2_fn = math.log2
    log1p_fn = math.log1p
    non_alnum_sub = _NON_ALNUM_SPACE_RE.sub
    counter_cls = Counter

    for analysis_line, raw_len, tok_count, uniq_keys, tpl_key in zip(
        clipped_lines,
        line_raw_lens,
        line_token_counts,
        line_uniq_tok_keys,
        line_tpl_keys,
        strict=True,
    ):
        line_len = len(analysis_line)
        if not line_len:
            raw_features.append((0.0, 0.0, 0.0, 0.0))
            rare_scores.append((0.0, 0.0))
            continue

        # Dim 1: length & token scale
        f_len = log1p_fn(raw_len) + 0.5 * log1p_fn(tok_count)

        # Dim 2: character entropy + non-alnum symbol ratio
        if line_len <= 1:
            entropy_norm = 0.0
        else:
            acc = 0.0
            for c in sorted(counter_cls(analysis_line).values()):
                acc += clog2[c] if c < clog2_len else c * log2_fn(c)
            entropy_norm = (log2_fn(line_len) - acc / line_len) / 6.0
        alnum_space_len = len(non_alnum_sub("", analysis_line))
        sym_ratio = (line_len - alnum_space_len) / line_len
        f_entropy_sym = 0.7 * entropy_norm + 0.3 * sym_ratio

        # Dim 3: token IDF surprise (unique-token IDF mean + max IDF + hapax ratio)
        if uniq_keys:
            idf_sum = 0.0
            max_idf = 0.0
            hapax_count = 0
            for tkey in uniq_keys:
                v, is_hapax = token_idf_map[tkey]
                idf_sum += v
                if v > max_idf:
                    max_idf = v
                if is_hapax:
                    hapax_count += 1
            n_uniq = len(uniq_keys)
            f_idf = 0.5 * (idf_sum / n_uniq) + 0.3 * max_idf + 0.2 * (hapax_count / n_uniq)
        else:
            f_idf = 1.0

        # Dim 4: parser-independent structural template rarity
        f_tpl = tpl_idf_map[tpl_key]

        raw_features.append((f_len, f_entropy_sym, f_idf, f_tpl))
        rare_scores.append((f_idf, f_tpl))

    # Release intermediate token/template structures promptly for large batches.
    line_uniq_tok_keys.clear()
    line_tpl_keys.clear()
    token_df.clear()
    template_df.clear()

    z_vectors = _robust_z_columns(raw_features)
    protos = _build_prototypes(z_vectors)
    k = min(5, max(1, n // 20))

    # Precompute k-NN ball radius rad(r) for each PRDC-inspired prototype
    proto_radii: list[float] = []
    for p in protos:
        rad = _weighted_knn_distance((p[0], p[1], p[2], p[3]), protos, k, exclude_self=True)
        proto_radii.append(max(rad, 0.45))

    med_radius = max(_weighted_median(proto_radii, [p[4] for p in protos]), 0.45)
    has_dense_cluster = any(p[4] >= 2 for p in protos)
    proto_packed = [
        (
            p0,
            p1,
            p2,
            p3,
            w,
            (min(rad, med_radius * 1.5) if (has_dense_cluster and w < 2) else rad) ** 2,
            w <= 1,
        )
        for (p0, p1, p2, p3, w), rad in zip(protos, proto_radii, strict=True)
    ]

    line_scores: list[LineTypicalityScore] = []
    anomalies: list[LineTypicalityScore] = []
    prdc_cache: dict[
        tuple[int, int, int, int, int, int], tuple[float, float, bool, float, float]
    ] = {}
    mass_denom = max(1.0, n * 0.25)

    for idx, (analysis_line, z_vec, feat, (f_idf, f_tpl)) in enumerate(
        zip(clipped_lines, z_vectors, raw_features, rare_scores, strict=True), start=1
    ):
        if not analysis_line:
            score_obj = LineTypicalityScore(
                line=idx,
                anomaly_score=0.0,
                typicality=1.0,
                is_anomaly=False,
                precision_hit=True,
                density=1.0,
                knn_distance=0.0,
                features={
                    "length_scale": 0.0,
                    "entropy_symbol_ratio": 0.0,
                    "rare_ngram_idf": 0.0,
                    "template_distance": 0.0,
                },
                text=analysis_line,
            )
            line_scores.append(score_obj)
            continue

        z0, z1, z2, z3 = z_vec
        cache_key = (
            int(z0 * 100.0),
            int(z1 * 100.0),
            int(z2 * 100.0),
            int(z3 * 100.0),
            int(f_idf * 100.0),
            int(f_tpl * 100.0),
        )
        cached = prdc_cache.get(cache_key)
        if cached is not None:
            anomaly_score, typicality, precision_hit, density_r, knn_dist_r = cached
        else:
            precision_hit = False
            density_mass = 0
            min_ratio2 = float("inf")
            best_d2 = float("inf")
            best_w = 0

            for p0, p1, p2, p3, w, eff_rad2, is_singleton in proto_packed:
                d0 = z0 - p0
                d1 = z1 - p1
                d2_c = z2 - p2
                d3 = z3 - p3
                d2 = d0 * d0 + d1 * d1 + d2_c * d2_c + d3 * d3
                if d2 < best_d2:
                    best_d2 = d2
                    best_w = w
                if is_singleton and d2 <= 1e-12:
                    continue
                ratio2 = d2 / eff_rad2
                if ratio2 < min_ratio2:
                    min_ratio2 = ratio2
                if d2 <= eff_rad2:
                    precision_hit = True
                    density_mass += max(0, w - 1) if d2 <= 1e-12 else w

            min_ratio = 1.0 if min_ratio2 == float("inf") else math.sqrt(min_ratio2)

            if best_w >= k:
                knn_d2 = best_d2
            else:
                dists_d2 = [
                    (
                        (z0 - p0) ** 2 + (z1 - p1) ** 2 + (z2 - p2) ** 2 + (z3 - p3) ** 2,
                        w,
                    )
                    for p0, p1, p2, p3, w, _eff_rad2, _is_singleton in proto_packed
                ]
                dists_d2.sort()
                seen = 0
                knn_d2 = dists_d2[-1][0] if dists_d2 else 0.0
                for d2, w in dists_d2:
                    seen += w
                    knn_d2 = d2
                    if seen >= k:
                        break
            knn_dist = math.sqrt(knn_d2)

            density = min(1.0, density_mass / mass_denom)
            dist_ratio = knn_dist / med_radius
            dist_term = 1.0 - math.exp(-0.42 * max(0.0, dist_ratio - 0.55))
            precision_deficit = (
                0.0 if precision_hit else min(1.0, 0.5 + 0.25 * max(0.0, min_ratio - 1.0))
            )
            density_deficit = max(0.0, 1.0 - density) * 0.5 if not precision_hit else 0.0
            surprise_term = min(1.0, 0.55 * f_idf + 0.45 * f_tpl)

            if n < _MIN_LINES_FOR_TYPICALITY:
                # Tiny batches lack reliable frequency baselines; keep conservative unless strong z-outlier.
                z_mag = math.sqrt(z0 * z0 + z1 * z1 + z2 * z2 + z3 * z3) / 4.0
                raw_score = 0.35 * dist_term + 0.25 * surprise_term + 0.25 * min(1.0, z_mag / 2.0)
            else:
                raw_score = (
                    0.42 * dist_term
                    + 0.26 * surprise_term
                    + 0.20 * precision_deficit
                    + 0.12 * density_deficit
                )
                # Suppress false positives when the point falls strictly inside a dense normal cluster.
                if precision_hit and f_tpl < 0.35 and dist_ratio < 1.1:
                    raw_score *= 0.45

            anomaly_score = round(max(0.0, min(1.0, raw_score)), 4)
            typicality = round(1.0 - anomaly_score, 4)
            density_r = round(density, 4)
            knn_dist_r = round(knn_dist, 4)
            if len(prdc_cache) < _MAX_PRDC_CACHE:
                prdc_cache[cache_key] = (
                    anomaly_score,
                    typicality,
                    precision_hit,
                    density_r,
                    knn_dist_r,
                )

        is_anomaly = n >= _MIN_LINES_FOR_TYPICALITY and anomaly_score >= validated_threshold

        score_obj = LineTypicalityScore(
            line=idx,
            anomaly_score=anomaly_score,
            typicality=typicality,
            is_anomaly=is_anomaly,
            precision_hit=precision_hit,
            density=density_r,
            knn_distance=knn_dist_r,
            features={
                "length_scale": round(feat[0], 4),
                "entropy_symbol_ratio": round(feat[1], 4),
                "rare_ngram_idf": round(feat[2], 4),
                "template_distance": round(feat[3], 4),
            },
            text=analysis_line,
        )
        line_scores.append(score_obj)
        if is_anomaly:
            anomalies.append(score_obj)

    anomalies.sort(key=lambda item: (-item.anomaly_score, item.line))
    return LogTypicalityReport(
        scores=tuple(line_scores),
        anomalies=tuple(anomalies),
        threshold=validated_threshold,
        total_lines=n,
        prototype_count=len(protos),
    )
