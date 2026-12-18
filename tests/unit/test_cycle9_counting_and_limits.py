"""Cycle 9 PR 1 tests: C9-01 (occurrence counting) and C9-10 (nonnegative limit validation)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ast_backend import AstBackend
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.backends.cudf_backend import CuDFBackend
from tensor_grep.backends.cybert_backend import CybertBackend
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.rust_backend import RustCoreBackend
from tensor_grep.backends.stringzilla_backend import StringZillaBackend
from tensor_grep.backends.torch_backend import TorchBackend
from tensor_grep.cli import main as cli_main
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import ConfigurationError, Pipeline

# ---------------------------------------------------------------------------
# C9-01: Occurrence counting (--count-matches, -c -o) routing & refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("force_cpu", "config_kwargs"),
    [
        (True, {"count_matches": True}),
        (False, {"count_matches": True, "fixed_strings": True}),
        (True, {"count": True, "only_matching": True}),
        (False, {"count": True, "only_matching": True, "fixed_strings": True}),
    ],
)
def test_c9_01_pipeline_routes_occurrence_counting_to_ripgrep_when_available(
    monkeypatch: pytest.MonkeyPatch, force_cpu: bool, config_kwargs: dict[str, object]
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    pipeline = Pipeline(
        force_cpu=force_cpu,
        config=SearchConfig(query_pattern="tg", **config_kwargs),  # type: ignore[arg-type]
    )
    assert type(pipeline.backend) is RipgrepBackend
    assert pipeline.selected_backend_reason == "count_matches_rg_semantics"


@pytest.mark.parametrize(
    ("force_cpu", "config_kwargs"),
    [
        (True, {"count_matches": True}),
        (False, {"count_matches": True, "fixed_strings": True}),
        (True, {"count": True, "only_matching": True}),
        (False, {"count": True, "only_matching": True, "fixed_strings": True}),
    ],
)
def test_c9_01_pipeline_refuses_occurrence_counting_when_ripgrep_unavailable(
    monkeypatch: pytest.MonkeyPatch, force_cpu: bool, config_kwargs: dict[str, object]
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)
    with pytest.raises(BackendExecutionError, match="rg"):
        Pipeline(
            force_cpu=force_cpu,
            config=SearchConfig(query_pattern="tg", **config_kwargs),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "config_kwargs", [{"count_matches": True}, {"count": True, "only_matching": True}]
)
def test_ltl_occurrence_count_refuses_before_ripgrep_routing(
    monkeypatch: pytest.MonkeyPatch, config_kwargs: dict[str, bool]
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    with pytest.raises(ConfigurationError, match=r"--ltl.*occurrence count"):
        Pipeline(
            config=SearchConfig(query_pattern="alpha -> eventually beta", ltl=True, **config_kwargs)
        )


@pytest.mark.parametrize("flags", [["--count-matches"], ["-c", "-o"]])
def test_ltl_occurrence_count_cli_refuses_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str]
) -> None:
    if not RipgrepBackend().is_available():
        pytest.skip("rg is not available")
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["search", "--json", "--ltl", *flags, "alpha -> eventually beta", str(target)]
    )
    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "configuration_error"
    assert "--ltl" in payload["detail"]
    assert "occurrence count" in payload["detail"]


def test_ltl_invert_match_refuses_pipeline_backend_and_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\nother\n", encoding="utf-8")
    config = SearchConfig(query_pattern="alpha -> eventually beta", ltl=True, invert_match=True)
    with pytest.raises(ConfigurationError, match=r"--ltl.*invert"):
        Pipeline(config=config)
    with pytest.raises(ConfigurationError, match=r"--ltl.*invert"):
        CPUBackend().search(str(target), config.query_pattern or "", config)
    with pytest.raises(ConfigurationError, match=r"--ltl.*invert"):
        CPUBackend()._search_ltl(target, config.query_pattern or "", config)
    with pytest.raises(ConfigurationError, match=r"--ltl.*invert"):
        CPUBackend().search(
            str(target),
            config.query_pattern or "",
            SearchConfig(ltl=True, invert_match=True, count_matches=True),
        )
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    result = CliRunner().invoke(
        app, ["search", "--json", "--ltl", "-v", "--count", config.query_pattern, str(target)]
    )
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["error"] == "configuration_error"


@pytest.mark.parametrize(
    ("flags", "inverted"),
    [
        (["-v"], True),
        (["--no-invert-match"], False),
        (["-v", "--no-invert-match"], False),
        (["--no-invert-match", "-v"], True),
        (["--no-invert-match", "-v", "--no-invert-match"], False),
        (["-v", "--no-invert-match", "-v"], True),
    ],
)
def test_ltl_cli_resolves_invert_flag_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str], inverted: bool
) -> None:
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    result = CliRunner().invoke(
        app, ["search", "--json", "--ltl", *flags, "alpha -> eventually beta", str(target)]
    )
    payload = json.loads(result.stdout)
    if inverted:
        assert result.exit_code == 2, result.output
        assert payload["error"] == "configuration_error"
    else:
        assert result.exit_code in (0, 1), result.output
        assert "error" not in payload


def test_aggregate_json_last_repeated_no_invert_match_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary

    if resolve_ripgrep_binary() is None:
        pytest.skip("--no-invert-match is forwarded to rg; this case needs the rg binary")
    target = tmp_path / "sample.txt"
    target.write_text("hit\nhit\nmiss\n", encoding="utf-8")

    result = CliRunner().invoke(
        app,
        ["search", "--json", "--no-invert-match", "-v", "--no-invert-match", "hit", str(target)],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["total_matches"] == 2


def test_ltl_direct_config_resolves_no_invert_match(tmp_path: Path) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    config = SearchConfig(
        query_pattern="alpha -> eventually beta", ltl=True, invert_match=True, no_invert_match=True
    )
    assert isinstance(Pipeline(config=config).backend, CPUBackend)
    assert CPUBackend().search(str(target), config.query_pattern or "", config).total_matches == 2


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count_matches": True, "gpu_device_ids": [0]},
        {"count": True, "only_matching": True, "gpu_device_ids": [0]},
    ],
)
def test_c9_01_pipeline_explicit_gpu_rejects_occurrence_counting(
    monkeypatch: pytest.MonkeyPatch, config_kwargs: dict[str, object]
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    with pytest.raises(ConfigurationError, match="has no GPU backend"):
        Pipeline(
            force_cpu=False,
            config=SearchConfig(query_pattern="tg", **config_kwargs),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count_matches": True, "pcre2": True, "gpu_device_ids": [0]},
        {"count": True, "only_matching": True, "pcre2": True, "gpu_device_ids": [0]},
    ],
)
def test_c9_01_pipeline_explicit_gpu_with_pcre2_rejects_occurrence_counting(
    monkeypatch: pytest.MonkeyPatch, config_kwargs: dict[str, object]
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: True)
    with pytest.raises(ConfigurationError, match="has no GPU backend"):
        Pipeline(
            force_cpu=False,
            config=SearchConfig(query_pattern="tg", **config_kwargs),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count_matches": True},
        {"count": True, "only_matching": True},
    ],
)
def test_c9_01_pipeline_nlp_autoroute_routes_occurrence_counting_to_ripgrep(
    monkeypatch: pytest.MonkeyPatch, config_kwargs: dict[str, object]
) -> None:
    from tensor_grep.backends.cybert_backend import CybertBackend

    monkeypatch.setenv("TG_NLP_KEYWORD_AUTOROUTE", "1")
    monkeypatch.setattr(CybertBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)

    pipeline = Pipeline(
        force_cpu=False,
        config=SearchConfig(query_pattern="classify errors", **config_kwargs),  # type: ignore[arg-type]
    )
    assert type(pipeline.backend) is RipgrepBackend
    assert pipeline.selected_backend_reason == "count_matches_rg_semantics"

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)
    with pytest.raises(BackendExecutionError, match="rg"):
        Pipeline(
            force_cpu=False,
            config=SearchConfig(query_pattern="classify errors", **config_kwargs),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count_matches": True, "gpu_device_ids": [0]},
        {"count": True, "only_matching": True, "gpu_device_ids": [0]},
    ],
)
def test_c9_01_pipeline_nlp_autoroute_explicit_gpu_rejects_occurrence_counting(
    monkeypatch: pytest.MonkeyPatch, config_kwargs: dict[str, object]
) -> None:
    from tensor_grep.backends.cybert_backend import CybertBackend

    monkeypatch.setenv("TG_NLP_KEYWORD_AUTOROUTE", "1")
    monkeypatch.setattr(CybertBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)

    with pytest.raises(ConfigurationError, match="has no GPU backend"):
        Pipeline(
            force_cpu=False,
            config=SearchConfig(query_pattern="classify errors", **config_kwargs),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count_matches": True, "fixed_strings": True},
        {"count": True, "only_matching": True, "fixed_strings": True},
    ],
)
def test_c9_01_stringzilla_direct_refuses_occurrence_counting(
    tmp_path: Path, config_kwargs: dict[str, object]
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("tg tg\ntg\n", encoding="utf-8")
    with pytest.raises(BackendExecutionError):
        StringZillaBackend().search(
            str(target),
            "tg",
            config=SearchConfig(**config_kwargs),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count_matches": True},
        {"count": True, "only_matching": True},
    ],
)
def test_c9_01_cpu_backend_direct_refuses_occurrence_counting(
    tmp_path: Path, config_kwargs: dict[str, object]
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("tg tg\ntg\n", encoding="utf-8")
    with pytest.raises(BackendExecutionError):
        CPUBackend().search(
            str(target),
            "tg",
            config=SearchConfig(**config_kwargs),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("extra_args", "expected_matches"),
    [
        (["--count-matches"], 3),
        (["--force-cpu", "--count-matches"], 3),
        (["-F", "--count-matches"], 3),
        (["-c", "-o"], 3),
        (["--force-cpu", "-c", "-o"], 3),
        (["-c"], 2),
    ],
)
def test_c9_01_cli_occurrence_counting_vs_line_counting_with_rg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra_args: list[str],
    expected_matches: int,
) -> None:
    if not RipgrepBackend().is_available():
        pytest.skip("rg is not available")
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)

    target = tmp_path / "sample.txt"
    target.write_text("tg tg\ntg\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["search", "--json", *extra_args, "tg", str(target)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["total_matches"] == expected_matches


@pytest.mark.parametrize("flags", [["--count-matches"], ["-c", "-o"]])
def test_c9_01_cli_occurrence_counting_refuses_when_rg_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str]
) -> None:
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)

    target = tmp_path / "sample.txt"
    target.write_text("tg tg\ntg\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["search", "--json", *flags, "tg", str(target)])
    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"] == "count_matches_requires_ripgrep"

    # Positive control: plain -c still succeeds without rg (line count == 2).
    control = CliRunner().invoke(app, ["search", "--json", "-c", "tg", str(target)])
    assert control.exit_code == 0, control.output
    control_payload = json.loads(control.stdout)
    assert control_payload["total_matches"] == 2


@pytest.mark.parametrize("flags", [["-c", "-o", "-v"], ["--count-matches", "-v"]])
def test_inverted_count_is_line_count_without_rg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str]
) -> None:
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    target = tmp_path / "sample.txt"
    target.write_text("tg tg\nother\nthird\ntg\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["search", "--json", *flags, "tg", str(target)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["total_matches"] == 2


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count": True, "only_matching": True, "invert_match": True},
        {"count_matches": True, "invert_match": True},
    ],
)
def test_inverted_count_backend_guard_allows_line_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_kwargs: dict[str, bool]
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("tg tg\nother\nthird\ntg\n", encoding="utf-8")
    config = SearchConfig(query_pattern="tg", **config_kwargs)
    assert CPUBackend().search(str(target), "tg", config).total_matches == 2
    config.fixed_strings = True
    monkeypatch.setitem(sys.modules, "stringzilla", ModuleType("stringzilla"))
    assert StringZillaBackend().search(str(target), "tg", config).total_matches == 2


# ---------------------------------------------------------------------------
# C9-10: Negative limit CLI & backend validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "limit_args",
    [
        ["-m", "-1"],
        ["--force-cpu", "-m", "-1"],
        ["--force-cpu", "-C", "1", "-m", "-1"],
        ["--force-cpu", "-w", "-m", "-1"],
        ["-d", "-1"],
        ["--force-cpu", "-d", "-1"],
        ["-C", "-1"],
        ["-B", "-1"],
        ["-A", "-1"],
        ["-M", "-1"],
        ["-j", "-1"],
    ],
)
def test_c9_10_cli_rejects_negative_limits_json_before_scanning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit_args: list[str]
) -> None:
    from tensor_grep.io.directory_scanner import DirectoryScanner

    def _fail_walk(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("DirectoryScanner.walk must not run on negative limits")

    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(DirectoryScanner, "walk", _fail_walk)
    target = tmp_path / "sample.txt"
    target.write_text("tg\ntg\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["search", "--json", *limit_args, "tg", str(target)])
    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"] == "configuration_error"


def test_c9_10_cli_rejects_negative_limit_plain_text_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    target = tmp_path / "sample.txt"
    target.write_text("tg\ntg\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["search", "-m", "-1", "tg", str(target)])
    assert result.exit_code == 2, result.output
    assert "Error:" in result.output


@pytest.mark.parametrize(
    ("limit_args", "expected_exit", "expected_matches"),
    [
        (["-m", "0"], 1, 0),
        (["-C", "0"], 0, 2),
        (["-d", "0"], 0, 2),
        (["-j", "0"], 0, 2),
    ],
)
def test_c9_10_cli_accepts_zero_limits_positive_control(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    limit_args: list[str],
    expected_exit: int,
    expected_matches: int,
) -> None:
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    target = tmp_path / "sample.txt"
    target.write_text("tg\ntg\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["search", "--json", "--force-cpu", *limit_args, "tg", str(target)]
    )
    assert result.exit_code == expected_exit, result.output
    payload = json.loads(result.stdout)
    assert payload["total_matches"] == expected_matches


def test_c9_10_cli_accepts_max_columns_zero_positive_control(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli_main, "resolve_native_tg_binary", lambda: None)
    target = tmp_path / "sample.txt"
    target.write_text("tg\ntg\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["search", "-M", "0", "tg", str(target)])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"max_count": -1},
        {"max_count": -1, "word_regexp": True},
        {"max_count": -1, "context": 1},
        {"max_count": -1, "ltl": True},
        {"max_count": -1, "fixed_strings": True},
    ],
)
def test_c9_10_cpu_backend_negative_max_count_raises(
    tmp_path: Path, config_kwargs: dict[str, object]
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\nalpha\nbeta\n", encoding="utf-8")
    pattern = "alpha -> eventually beta" if config_kwargs.get("ltl") else "alpha"

    with pytest.raises(ConfigurationError, match="max_count"):
        CPUBackend().search(
            str(target),
            pattern,
            config=SearchConfig(**config_kwargs),  # type: ignore[arg-type]
        )


def test_c9_10_stringzilla_negative_max_count_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nalpha\nalpha\n", encoding="utf-8")

    # Indexed path (len >= 3)
    with pytest.raises(ConfigurationError, match="max_count"):
        StringZillaBackend().search(
            str(target), "alpha", config=SearchConfig(fixed_strings=True, max_count=-1)
        )

    # Non-indexed path
    monkeypatch.setenv("TENSOR_GREP_STRING_INDEX", "0")
    with pytest.raises(ConfigurationError, match="max_count"):
        StringZillaBackend().search(
            str(target), "alpha", config=SearchConfig(fixed_strings=True, max_count=-1)
        )


@pytest.mark.parametrize(
    "backend_type",
    [RustCoreBackend, AstBackend, AstGrepWrapperBackend, CuDFBackend, TorchBackend],
)
def test_other_direct_backends_reject_negative_max_count(
    backend_type: type, tmp_path: Path
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="max_count"):
        backend_type().search(str(target), "alpha", SearchConfig(max_count=-1))


def test_cybert_and_ast_batch_reject_negative_max_count_before_work() -> None:
    config = SearchConfig(max_count=-1)
    with pytest.raises(ConfigurationError, match="max_count"):
        CybertBackend().search("missing.txt", "alpha", config)
    with pytest.raises(ConfigurationError, match="max_count"):
        AstGrepWrapperBackend().search_many(["missing.py"], "alpha", config)


def test_c9_01_effective_inversion_respects_no_invert_match_in_occurrence_mode() -> None:
    from tensor_grep.core.config import SearchConfig, is_occurrence_count_mode

    assert is_occurrence_count_mode(SearchConfig(count_matches=True)) is True
    assert is_occurrence_count_mode(SearchConfig(count_matches=True, invert_match=True)) is False
    assert (
        is_occurrence_count_mode(
            SearchConfig(count_matches=True, invert_match=True, no_invert_match=True)
        )
        is True
    )
