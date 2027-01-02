"""The MCP envelope must name a deadline as the CLI does."""

import pytest

from tensor_grep.cli.incompleteness import unified_incomplete_envelope

_HIT = {"partial": True, "deadline_limit": {"deadline_exceeded": True}}


@pytest.mark.parametrize("extra", [{}, {"result_incomplete": True}])
def test_a_deadline_is_remediable(extra: dict[str, object]) -> None:
    assert unified_incomplete_envelope({**_HIT, **extra}) == {
        "status": True,
        "cause": "deadline",
        "budget_remediable": True,
    }


def test_an_unreadable_path_still_wins() -> None:
    envelope = unified_incomplete_envelope({**_HIT, "unreadable_paths": {"count": 1}})
    assert (envelope["cause"], envelope["budget_remediable"]) == ("unreadable_path", False)


def test_a_reason_that_is_not_a_budget_is_kept() -> None:
    envelope = unified_incomplete_envelope({**_HIT, "incomplete_reason": "backend failed"})
    assert (envelope["cause"], envelope["budget_remediable"]) == ("backend failed", False)
