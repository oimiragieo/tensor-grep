"""Risk-tier scoring helpers for diff-impact."""

from __future__ import annotations

_TIERS = ("medium", "high", "critical")
# The thresholds of medium, high and critical: the one place that holds these numbers.
_SCORES = (0.15, 0.4, 0.7)
_FILES = (3, 10, 25)
_CALLERS = (5, 20, 50)


def blast_radius_score(affected_files_count: int, callers_count: int) -> float:
    """A score in [0, 1) that meets the score thresholds exactly at the count thresholds."""
    _, high, critical = _SCORES
    x = max(affected_files_count / _FILES[2], callers_count / _CALLERS[2])
    if x <= high:
        score = x
    elif x <= 1:
        score = high + (critical - high) * (x - high) / (1 - high)
    else:
        score = 1 - (1 - critical) / x
    return round(score, 3)


def _calculate_risk_tier(
    blast_radius_score: float, affected_files_count: int, callers_count: int
) -> str:
    """The highest tier whose score, affected-file or caller threshold is reached, else low."""
    return _calculate_risk_tier_with_reasons(
        blast_radius_score, affected_files_count, callers_count
    )[0]


def _calculate_risk_tier_with_reasons(
    blast_radius_score: float, affected_files_count: int, callers_count: int
) -> tuple[str, list[str]]:
    tier = "low"
    reasons: list[str] = []
    for name, score, files, callers in zip(_TIERS, _SCORES, _FILES, _CALLERS, strict=True):
        for reached, code in (
            (blast_radius_score >= score, f"score_ge_{score}".replace(".", "_")),
            (affected_files_count >= files, f"affected_files_ge_{files}"),
            (callers_count >= callers, f"callers_ge_{callers}"),
        ):
            if reached:
                reasons.append(code)
                tier = name
    return tier, sorted(reasons)


def apply_incomplete_evidence_floor(
    risk_tier: str, risk_reasons: list[str], score: float
) -> tuple[str, list[str], float]:
    """Small counts reassure only when the evidence is complete: otherwise at least high."""
    return (
        risk_tier if risk_tier == "critical" else "high",
        sorted({*risk_reasons, "incomplete_evidence"}),
        max(score, _SCORES[1]),
    )
