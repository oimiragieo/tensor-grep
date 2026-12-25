"""A guessed caller is never presented as resolved, on the command line, with a real Rust guess."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import repo_map_graph

# `gone` has no file, so `make(1)` is a 0.2 guess; `create(2)` resolves to real.rs.
_API = """use crate::gone::create as make;
use crate::real::create;

pub fn guessed() {
    make(1);
}

pub fn resolved() {
    create(2);
}
"""


def _tg(*args: str) -> str:
    run = subprocess.run(
        [sys.executable, "-m", "tensor_grep", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=600,
    )
    assert run.returncode == 0, run.stderr
    return run.stdout


def _project(root: Path, api: str) -> str:
    (root / "src").mkdir()
    (root / "Cargo.toml").write_text('[package]\nname="x"\nversion="0.1.0"\n', encoding="utf-8")
    (root / "src/main.rs").write_text("mod gone;\nmod real;\nmod api;\n", encoding="utf-8")
    (root / "src/api.rs").write_text(api, encoding="utf-8")
    (root / "src/real.rs").write_text("pub fn create(x: i32) -> i32 { x }\n", encoding="utf-8")
    return str(root)


@pytest.fixture(scope="module")
def mixed(tmp_path_factory: pytest.TempPathFactory) -> str:
    return _project(tmp_path_factory.mktemp("mixed"), _API)


@pytest.fixture(scope="module")
def only_guess(tmp_path_factory: pytest.TempPathFactory) -> str:
    api = "use crate::gone::create as make;\n\npub fn guessed() {\n    make(1);\n}\n"
    return _project(tmp_path_factory.mktemp("guess"), api)


def _radius(root: str, *extra: str) -> dict[str, Any]:
    return json.loads(_tg("blast-radius", root, "create", "--json", *extra))


def test_the_output_limited_tree_keeps_the_mark(only_guess: str) -> None:
    payload = _radius(only_guess)

    assert [row["resolution_confidence"] for row in payload["callers"]] == [0.2], "fixture"
    assert "api.rs (uncertain caller: check it)" in payload["rendered_caller_tree"]


def test_a_guess_is_judged_per_call_not_per_file(mixed: str) -> None:
    payload = _radius(mixed)

    assert sorted(row["resolution_confidence"] <= 0.2 for row in payload["callers"]) == [
        False,
        True,
    ], "fixture"
    counts = payload["graph_trust_summary"]["evidence_counts"]
    assert (counts["parser_backed"], counts["heuristic"]) == (1, 1), counts
    assert "api.rs (some calls uncertain: check them)" in payload["rendered_caller_tree"]
    plan = json.loads(_tg("edit-plan", mixed, "create", "--json"))["edit_plan_seed"]
    spans = {span["symbol"]: span["rationale"] for span in plan["related_spans"]}
    assert "may call" in spans["guessed"] and "directly calls" in spans["resolved"], spans
    edits = {
        e["start_line"]: e for e in plan["suggested_edits"] if e["edit_kind"] == "caller-update"
    }
    assert edits[5]["confidence"] <= 0.2 and "check" in edits[5]["rationale"], edits
    assert edits[9]["confidence"] > 0.2 and "resolution_confidence" not in edits[9], edits


def test_the_mermaid_edge_says_uncertain(mixed: str, only_guess: str) -> None:
    assert "-->|L4 uncertain| target" in _tg("blast-radius", only_guess, "create", "--mermaid")
    assert "-->|2 calls, 1 uncertain| target" in _tg("blast-radius", mixed, "create", "--mermaid")


def test_the_agent_shows_no_confirmed_edge_for_a_guess(only_guess: str) -> None:
    capsule = json.loads(_tg("agent", only_guess, "create", "--plan-hops", "--json"))

    assert capsule["related_call_sites"][0]["resolution_confidence"] == 0.2
    assert "unconfirmed" in capsule["related_call_sites"][0]["reason"]
    assert not [e for e in capsule["investigation_hops"]["edges"] if "calls" in e["relation"]]
    reasons = [r["reason"] for r in capsule["route_rationale"]]
    assert not any(reason.startswith("verified") for reason in reasons), reasons


def test_prepare_and_the_callers_text_show_the_guess(mixed: str) -> None:
    floor = json.loads(_tg("prepare", mixed, "create", "--json"))["blast_radius_floor"]
    rows = {row["line"]: row for row in floor["top_callers"]}
    assert rows[5]["resolution_confidence"] == 0.2, rows
    assert "resolution_confidence" not in rows[9], rows
    lines = _tg("callers", mixed, "create").splitlines()
    assert [line.endswith(" (uncertain)") for line in lines if "api.rs" in line] == [True, False], (
        lines
    )


def test_an_import_behind_only_guesses_is_worded_as_a_check(tmp_path: Path) -> None:
    # No `mod` line leads to orphan.rs, so what `invoice::create` names there is a guess.
    root = _project(tmp_path, _API)
    (tmp_path / "src/invoice.rs").write_text(
        "pub fn create(x: i32) -> i32 { x }\n", encoding="utf-8"
    )
    (tmp_path / "src/real.rs").unlink()
    (tmp_path / "src/api.rs").unlink()
    (tmp_path / "src/main.rs").write_text("fn main() {}\n", encoding="utf-8")
    (tmp_path / "src/orphan.rs").write_text(
        "use invoice::create as make;\n\npub fn run() {\n    make(1);\n}\n", encoding="utf-8"
    )
    plan = json.loads(_tg("edit-plan", root, "create", "--json"))["edit_plan_seed"]

    imports = [e for e in plan["suggested_edits"] if e["edit_kind"] == "import-update"]
    assert imports, plan["suggested_edits"]
    assert (
        imports[0]["rationale"].startswith("may import create") and imports[0]["confidence"] <= 0.2
    )


@pytest.mark.parametrize(("confidence", "uncertain"), [(0.2, True), (0.21, False), (None, False)])
def test_uncertain_means_at_or_below_the_confirmed_edge_threshold(
    confidence: float | None, uncertain: bool
) -> None:
    row = {} if confidence is None else {"resolution_confidence": confidence}
    assert repo_map_graph.is_uncertain_caller(row) is uncertain
