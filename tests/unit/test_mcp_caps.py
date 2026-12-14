"""TDD coverage for Cluster A of the MCP unbounded-scan audit .

Several MCP tools used to call `build_repo_map` / the `build_symbol_*` builders with an
implicit `max_repo_files=None` (no cap), which lets an MCP agent trigger a full-repo
walk/parse on a large monorepo. `tg_symbol_impact` already forwarded
`_DEFAULT_MCP_REPO_SCAN_LIMIT` correctly (see `test_mcp_context_render_exposes_and_forwards_max_repo_files`
in test_profiling_cli_mcp.py for the sibling pattern this file mirrors). These tests assert
that every remaining unbounded MCP symbol/AST tool now exposes and forwards the same cap.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_mcp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENSOR_GREP_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dummy.py").write_text("def create_invoice():\n    pass\n", encoding="utf-8")


def test_mcp_symbol_defs_exposes_and_forwards_max_repo_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_defs)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_defs(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_defs", fake_build_symbol_defs)

    payload = json.loads(mcp_server.tg_symbol_defs("create_invoice", ".", max_repo_files=17))

    assert payload["ok"] is True
    assert captured["symbol"] == "create_invoice"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being forwarded to the builder.
    assert Path(str(captured["path"])).name.startswith("tensor-grep-mcp-scan-")
    assert captured["max_repo_files"] == 17


def test_mcp_symbol_source_exposes_and_forwards_max_repo_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H1 : `tg_symbol_source` called `build_symbol_source`
    with no cap, defaulting to an unbounded `build_repo_map`. Same one-param fix as the
    other symbol/AST tools in this file."""
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_source)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_source(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_source", fake_build_symbol_source)

    payload = json.loads(mcp_server.tg_symbol_source("create_invoice", ".", max_repo_files=41))

    assert payload["ok"] is True
    assert captured["symbol"] == "create_invoice"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being forwarded to the builder.
    assert Path(str(captured["path"])).name.startswith("tensor-grep-mcp-scan-")
    assert captured["max_repo_files"] == 41


def test_mcp_symbol_refs_exposes_and_forwards_max_repo_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_refs)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_refs(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_refs", fake_build_symbol_refs)

    payload = json.loads(mcp_server.tg_symbol_refs("create_invoice", ".", max_repo_files=19))

    assert payload["ok"] is True
    assert captured["symbol"] == "create_invoice"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being forwarded to the builder.
    assert Path(str(captured["path"])).name.startswith("tensor-grep-mcp-scan-")
    assert captured["max_repo_files"] == 19


def test_mcp_symbol_callers_exposes_and_forwards_max_repo_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_callers)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_callers(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_callers", fake_build_symbol_callers)

    payload = json.loads(mcp_server.tg_symbol_callers("create_invoice", ".", max_repo_files=23))

    assert payload["ok"] is True
    assert captured["symbol"] == "create_invoice"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being forwarded to the builder.
    assert Path(str(captured["path"])).name.startswith("tensor-grep-mcp-scan-")
    assert captured["max_repo_files"] == 23


def test_mcp_symbol_blast_radius_exposes_and_forwards_max_repo_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_blast_radius)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_blast_radius(
        symbol: str, path: str, **kwargs: object
    ) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_blast_radius", fake_build_symbol_blast_radius)

    payload = json.loads(
        mcp_server.tg_symbol_blast_radius("create_invoice", ".", max_repo_files=29)
    )

    assert payload["ok"] is True
    assert captured["symbol"] == "create_invoice"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being forwarded to the builder.
    assert Path(str(captured["path"])).name.startswith("tensor-grep-mcp-scan-")
    assert captured["max_repo_files"] == 29


def test_mcp_symbol_blast_radius_plan_exposes_and_forwards_max_repo_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server, repo_map

    signature = inspect.signature(mcp_server.tg_symbol_blast_radius_plan)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_blast_radius_plan(
        symbol: str, path: str, **kwargs: object
    ) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    # tg_symbol_blast_radius_plan imports the builder lazily inside the function body on
    # every call, so the patch target is the source module attribute, not mcp_server's.
    monkeypatch.setattr(
        repo_map, "build_symbol_blast_radius_plan", fake_build_symbol_blast_radius_plan
    )

    payload = json.loads(
        mcp_server.tg_symbol_blast_radius_plan("create_invoice", ".", max_repo_files=31)
    )

    assert payload["ok"] is True
    assert captured["symbol"] == "create_invoice"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being forwarded to the builder.
    assert Path(str(captured["path"])).name.startswith("tensor-grep-mcp-scan-")
    assert captured["max_repo_files"] == 31


def test_mcp_symbol_blast_radius_render_exposes_and_forwards_max_repo_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_blast_radius_render)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_blast_radius_render(
        symbol: str, path: str, **kwargs: object
    ) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(
        mcp_server, "build_symbol_blast_radius_render", fake_build_symbol_blast_radius_render
    )

    payload = json.loads(
        mcp_server.tg_symbol_blast_radius_render("create_invoice", ".", max_repo_files=37)
    )

    assert payload["ok"] is True
    assert captured["symbol"] == "create_invoice"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being forwarded to the builder.
    assert Path(str(captured["path"])).name.startswith("tensor-grep-mcp-scan-")
    assert captured["max_repo_files"] == 37


def test_mcp_ast_search_exposes_max_repo_files_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_ast_search)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT


def test_mcp_ast_search_bounds_the_directory_walk_instead_of_scanning_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MAP-BUILD/scan itself must be bounded: `tg_ast_search` must stop invoking the
    AST backend once `max_repo_files` files have been searched, instead of exhausting the
    full `scanner.walk()` iterator (an unscoped full-monorepo walk/parse == MCP DoS)."""
    from unittest.mock import MagicMock, patch

    from tensor_grep.cli import mcp_server
    from tensor_grep.core.result import SearchResult

    fake_backend = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "AstGrepWrapperBackend"
        pipeline.selected_backend_reason = "ast_grep_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.scan_truncated = False
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py", "c.py", "d.py", "e.py"]

        out = mcp_server.tg_ast_search("def $A():", "python", ".", max_repo_files=2)

    payload = json.loads(out)
    # Only the first `max_repo_files` files reach the backend -- the walk is bounded, not
    # merely the rendered output.
    assert fake_backend.search.call_count == 2
    assert payload["scan_limit"]["max_repo_files"] == 2
    assert payload["scan_limit"]["scanned_files"] == 2
    assert payload["scan_limit"]["possibly_truncated"] is True
    assert payload["truncated"] is True


def test_mcp_ast_search_reports_no_cap_hit_when_under_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock, patch

    from tensor_grep.cli import mcp_server
    from tensor_grep.core.result import SearchResult

    fake_backend = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "AstGrepWrapperBackend"
        pipeline.selected_backend_reason = "ast_grep_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.scan_truncated = False
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py"]

        out = mcp_server.tg_ast_search("def $A():", "python", ".", max_repo_files=512)

    payload = json.loads(out)
    assert fake_backend.search.call_count == 2
    assert payload["scan_limit"]["scanned_files"] == 2
    assert payload["scan_limit"]["possibly_truncated"] is False
    assert payload["truncated"] is False


def test_mcp_search_exposes_max_repo_files_default() -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_search)
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT


def test_mcp_search_bounds_the_non_ripgrep_directory_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    """M2 : when the pipeline picks a non-RipgrepBackend (rg
    absent / GPU / hybrid / python-regex), `tg_search` used to loop `scanner.walk(path)`
    per-file with no cap other than DirectoryScanner's 200k-entry defensive budget. Must
    stop invoking the backend once `max_repo_files` files have been searched."""
    from unittest.mock import MagicMock, patch

    from tensor_grep.cli import mcp_server
    from tensor_grep.core.result import SearchResult

    fake_backend = type("FakePythonRegexBackend", (), {"search": MagicMock()})()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "FakePythonRegexBackend"
        pipeline.selected_backend_reason = "no-ripgrep"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.scan_truncated = False
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py", "c.py", "d.py", "e.py"]

        out = mcp_server.tg_search("needle", ".", max_repo_files=2)

    payload = json.loads(out)
    assert fake_backend.search.call_count == 2
    assert payload["scan_limit"]["max_repo_files"] == 2
    assert payload["scan_limit"]["scanned_files"] == 2
    assert payload["scan_limit"]["possibly_truncated"] is True
    assert payload["truncated"] is True


def test_mcp_search_reports_no_cap_hit_when_under_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock, patch

    from tensor_grep.cli import mcp_server
    from tensor_grep.core.result import SearchResult

    fake_backend = type("FakePythonRegexBackend", (), {"search": MagicMock()})()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "FakePythonRegexBackend"
        pipeline.selected_backend_reason = "no-ripgrep"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.scan_truncated = False
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py"]

        out = mcp_server.tg_search("needle", ".", max_repo_files=512)

    payload = json.loads(out)
    assert fake_backend.search.call_count == 2
    assert payload["scan_limit"]["scanned_files"] == 2
    assert payload["scan_limit"]["possibly_truncated"] is False
    assert payload["truncated"] is False


def test_mcp_search_folds_scanner_scan_truncated_into_possibly_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review LOW: DirectoryScanner's own 200k-entry defensive traversal budget
    (`scanner.scan_truncated`) can trip and truncate the walk BELOW `max_repo_files`,
    without the per-file counter ever reaching the cap. `possibly_truncated` must still
    surface that so an agent caller never reads it as a complete scan."""
    from unittest.mock import MagicMock, patch

    from tensor_grep.cli import mcp_server
    from tensor_grep.core.result import SearchResult

    fake_backend = type("FakePythonRegexBackend", (), {"search": MagicMock()})()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "FakePythonRegexBackend"
        pipeline.selected_backend_reason = "no-ripgrep"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        # Only 2 files surfaced by walk() (well under max_repo_files=512), but the
        # scanner's own entry budget tripped mid-walk.
        mock_scanner.return_value.scan_truncated = True
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py"]

        out = mcp_server.tg_search("needle", ".", max_repo_files=512)

    payload = json.loads(out)
    assert fake_backend.search.call_count == 2
    assert payload["scan_limit"]["scanned_files"] == 2
    assert payload["scan_limit"]["possibly_truncated"] is True
    assert payload["truncated"] is True


# audit #95 Part 2: `deadline` on the 5 MCP symbol tools that already accepted
# `max_repo_files` but not `deadline` -- every underlying repo_map.py builder already accepts
# `deadline_seconds: float | None = None` (zero new builder logic), so this is a pure
# expose-and-forward, same shape as the max_repo_files tests above.


def test_mcp_symbol_impact_exposes_and_forwards_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_impact)
    assert signature.parameters["deadline"].default is None
    assert signature.parameters["max_repo_files"].default == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT

    captured: dict[str, object] = {}

    def fake_build_symbol_impact(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured["symbol"] = symbol
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_impact", fake_build_symbol_impact)

    payload = json.loads(
        mcp_server.tg_symbol_impact("create_invoice", ".", max_repo_files=17, deadline=8.5)
    )

    assert payload["ok"] is True
    assert captured["max_repo_files"] == 17
    assert captured["deadline_seconds"] == 8.5

    mcp_server.tg_symbol_impact("create_invoice", ".", "native", 3.25)

    assert captured["max_repo_files"] == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT
    assert captured["deadline_seconds"] == 3.25


def test_mcp_symbol_impact_deadline_defaults_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import mcp_server

    captured: dict[str, object] = {}

    def fake_build_symbol_impact(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_impact", fake_build_symbol_impact)

    mcp_server.tg_symbol_impact("create_invoice", ".")

    assert captured["deadline_seconds"] is None


def test_tg_impact_forwards_max_repo_files(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import mcp_server

    captured: dict[str, object] = {}

    def fake_symbol_impact(**kwargs: object) -> str:
        captured.update(kwargs)
        return "{}"

    monkeypatch.setattr(mcp_server, "tg_symbol_impact", fake_symbol_impact)

    mcp_server.tg_impact(action="impact", symbol="create_invoice", max_repo_files=17)

    assert captured["max_repo_files"] == 17


def test_mcp_symbol_refs_exposes_and_forwards_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_refs)
    assert signature.parameters["deadline"].default is None

    captured: dict[str, object] = {}

    def fake_build_symbol_refs(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_refs", fake_build_symbol_refs)

    payload = json.loads(mcp_server.tg_symbol_refs("create_invoice", ".", deadline=4.0))

    assert payload["ok"] is True
    assert captured["deadline_seconds"] == 4.0


def test_mcp_symbol_callers_exposes_and_forwards_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_callers)
    assert signature.parameters["deadline"].default is None

    captured: dict[str, object] = {}

    def fake_build_symbol_callers(symbol: str, path: str, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_callers", fake_build_symbol_callers)

    payload = json.loads(mcp_server.tg_symbol_callers("create_invoice", ".", deadline=12.0))

    assert payload["ok"] is True
    assert captured["deadline_seconds"] == 12.0


def test_mcp_file_importers_exposes_and_forwards_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_file_importers)
    assert signature.parameters["deadline"].default is None

    captured: dict[str, object] = {}

    def fake_build_file_importers(file: str, path: str, **kwargs: object) -> dict[str, object]:
        captured["file"] = file
        captured["path"] = path
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_file_importers", fake_build_file_importers)

    payload = json.loads(mcp_server.tg_file_importers("dummy.py", ".", deadline=6.5))

    assert payload["ok"] is True
    assert captured["deadline_seconds"] == 6.5


def test_mcp_symbol_blast_radius_exposes_and_forwards_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import mcp_server

    signature = inspect.signature(mcp_server.tg_symbol_blast_radius)
    assert signature.parameters["deadline"].default is None

    captured: dict[str, object] = {}

    def fake_build_symbol_blast_radius(
        symbol: str, path: str, **kwargs: object
    ) -> dict[str, object]:
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "build_symbol_blast_radius", fake_build_symbol_blast_radius)

    payload = json.loads(mcp_server.tg_symbol_blast_radius("create_invoice", ".", deadline=15.0))

    assert payload["ok"] is True
    assert captured["deadline_seconds"] == 15.0
