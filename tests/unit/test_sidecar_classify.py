import gzip
import json
import sys
import types

from typer.testing import CliRunner


def test_sidecar_console_text_uses_lf_even_on_windows(monkeypatch):
    from tensor_grep import sidecar

    monkeypatch.setattr(sidecar.os, "linesep", "\n")
    assert sidecar._console_text("") == ""
    assert sidecar._console_text("one\nsecond\n") == "one\nsecond\n"
    monkeypatch.setattr(sidecar.os, "linesep", "\r\n")
    assert sidecar._console_text("one\nsecond\r\n") == "one\nsecond\n"


def test_sidecar_classify_empty_content_reports_diagnostic(monkeypatch):
    """Audit MED: classifying empty content returned exit 1 with NO stdout AND no stderr —
    zero diagnostic, unlike every other early-return branch in _classify_payload. It must
    populate stderr so a caller (e.g. classifying a zero-byte log) gets a real message."""
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    _stdout, stderr, exit_code = _classify_payload(["--format", "json"], {"content": ""})

    assert exit_code == 1
    assert stderr.strip()  # a non-empty explanatory message, not a silent failure


def test_sidecar_classify_defaults_to_fast_local_heuristics(monkeypatch):
    from tensor_grep.sidecar import _classify_payload

    class _ExplodingBackend:
        def __init__(self) -> None:
            raise AssertionError("default classify should not probe CyBERT")

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_ExplodingBackend),
    )

    stdout, stderr, exit_code = _classify_payload(
        ["--format", "json"],
        {"content": "INFO startup ok\nERROR database failed\n"},
    )

    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    stripped = [
        {k: v for k, v in item.items() if k not in ("anomaly_score", "typicality")}
        for item in payload["classifications"]
    ]
    assert stripped == [
        {
            "label": "info",
            "confidence": 0.8,
            "file": None,
            "path": None,
            "line": 1,
            "snippet": "INFO startup ok",
        },
        {
            "label": "error",
            "confidence": 0.95,
            "file": None,
            "path": None,
            "line": 2,
            "snippet": "ERROR database failed",
        },
    ]
    assert all(
        0.0 <= item["anomaly_score"] <= 1.0 and 0.0 <= item["typicality"] <= 1.0
        for item in payload["classifications"]
    )


def test_sidecar_classify_file_path_uses_fast_local_heuristics_by_default(monkeypatch, tmp_path):
    from tensor_grep.sidecar import _classify_payload

    class _ExplodingBackend:
        def __init__(self) -> None:
            raise AssertionError("default classify should not probe CyBERT")

    log_path = tmp_path / "app.log"
    log_path.write_text("WARNING latency is high\n", encoding="utf-8")
    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_ExplodingBackend),
    )

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json", str(log_path)],
        None,
    )

    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    stripped = [
        {k: v for k, v in item.items() if k not in ("anomaly_score", "typicality")}
        for item in payload["classifications"]
    ]
    assert stripped == [
        {
            "label": "warn",
            "confidence": 0.85,
            "file": str(log_path.resolve()),
            "path": str(log_path.resolve()),
            "line": 1,
            "snippet": "WARNING latency is high",
        }
    ]


def test_sidecar_classify_json_reports_local_provider_metadata(monkeypatch):
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json"],
        {"content": "INFO startup ok\n"},
    )

    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    assert payload["classification_backend"] == {
        "provider_requested": "heuristic",
        "provider_used": "heuristic",
        "provider_status": "local",
        "fallback_reason": None,
        "cache": {
            "status": "not_applicable",
            "offline": {"enabled": False, "sources": []},
        },
    }


def test_python_cli_classify_defaults_to_fast_local_heuristics(monkeypatch, tmp_path):
    from tensor_grep.cli.main import app

    class _ExplodingBackend:
        def __init__(self) -> None:
            raise AssertionError("default classify should not probe CyBERT")

    log_path = tmp_path / "app.log"
    log_path.write_text("fatal exception: cannot allocate memory\n", encoding="utf-8")
    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_ExplodingBackend),
    )

    result = CliRunner().invoke(app, ["classify", "--format", "json", str(log_path)])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    stripped = [
        {k: v for k, v in item.items() if k not in ("anomaly_score", "typicality")}
        for item in payload["classifications"]
    ]
    assert stripped == [
        {
            "label": "error",
            "confidence": 0.95,
            "file": str(log_path.resolve()),
            "path": str(log_path.resolve()),
            "line": 1,
            "snippet": "fatal exception: cannot allocate memory",
        }
    ]
    assert payload["classification_backend"]["provider_status"] == "local"
    assert payload["classification_backend"]["provider_used"] == "heuristic"


def test_python_cli_classify_caps_json_output_by_default(monkeypatch, tmp_path):
    from tensor_grep.cli.main import app

    log_path = tmp_path / "app.log"
    log_path.write_text(
        "".join(f"INFO line {index}\n" for index in range(505)),
        encoding="utf-8",
    )
    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    result = CliRunner().invoke(app, ["classify", "--format", "json", str(log_path)])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert len(payload["classifications"]) == 500
    assert payload["line_budget"] == {
        "max_lines": 500,
        "total_lines": 505,
        "emitted_lines": 500,
        "omitted_lines": 5,
        "truncated": True,
    }


def test_python_cli_classify_reports_clear_error_for_literal_input():
    from tensor_grep.cli.main import app

    result = CliRunner().invoke(
        app,
        ["classify", "--format", "json", "2026-05-26 ERROR payment retry failed"],
    )

    assert result.exit_code == 1
    assert "classify expects a file path" in result.stderr
    assert "use --text for a literal string or --stdin to read from stdin" in result.stderr


def test_python_cli_classify_text_flag_classifies_literal(monkeypatch):
    """#92: --text classifies a literal string via the pure-Python front door."""
    from tensor_grep.cli.main import app

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    result = CliRunner().invoke(
        app,
        ["classify", "--format", "json", "--text", "2026-05-26 ERROR payment retry failed"],
    )

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert len(payload["classifications"]) == 1
    assert payload["classifications"][0]["label"] == "error"
    assert payload["classifications"][0]["file"] is None
    assert payload["classifications"][0]["path"] is None


def test_python_cli_classify_stdin_flag_classifies_piped_content(monkeypatch):
    """#92: --stdin classifies piped content via the pure-Python front door."""
    from tensor_grep.cli.main import app

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    result = CliRunner().invoke(
        app,
        ["classify", "--format", "json", "--stdin"],
        input="INFO ok\nERROR database failed\nWARN retrying\n",
    )

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert len(payload["classifications"]) == 3
    assert payload["classifications"][1]["label"] == "error"
    assert payload["classifications"][1]["file"] is None


def test_python_cli_classify_stdin_empty_input_degrades_cleanly():
    """TRAP coverage: empty stdin must exit cleanly, not hang and not crash."""
    from tensor_grep.cli.main import app

    result = CliRunner().invoke(app, ["classify", "--stdin"], input="")

    assert result.exit_code == 1
    assert "no content to classify" in result.stderr


def test_python_cli_classify_stdin_and_text_together_is_a_clean_error():
    from tensor_grep.cli.main import app

    result = CliRunner().invoke(app, ["classify", "--stdin", "--text", "literal"])

    assert result.exit_code == 1
    assert "--stdin" in result.stderr
    assert "--text" in result.stderr


def test_python_cli_classify_text_and_file_path_together_is_a_clean_error(tmp_path):
    from tensor_grep.cli.main import app

    log_path = tmp_path / "app.log"
    log_path.write_text("INFO ok\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["classify", "--text", "literal", str(log_path)])

    assert result.exit_code == 1
    assert "--text" in result.stderr
    assert "file path" in result.stderr


def test_sidecar_classify_accepts_explicit_max_lines(monkeypatch):
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json", "--max-lines", "2"],
        {"content": "INFO one\nWARN two\nERROR three\n"},
    )

    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    assert len(payload["classifications"]) == 2
    assert payload["line_budget"] == {
        "max_lines": 2,
        "total_lines": 3,
        "emitted_lines": 2,
        "omitted_lines": 1,
        "truncated": True,
    }


def test_sidecar_classify_uses_cybert_only_when_provider_is_explicit(monkeypatch, tmp_path):
    from tensor_grep.sidecar import _classify_payload

    class _CybertBackend:
        def classify(self, lines):
            return [{"label": "warn", "confidence": 0.77} for _line in lines]

    monkeypatch.setenv("TENSOR_GREP_CLASSIFY_PROVIDER", "cybert")
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "missing-hf-cache"))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_CybertBackend),
    )

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json"],
        {"content": "WARNING latency is high\n"},
    )

    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    stripped = [
        {k: v for k, v in item.items() if k not in ("anomaly_score", "typicality")}
        for item in payload["classifications"]
    ]
    assert stripped == [
        {
            "label": "warn",
            "confidence": 0.77,
            "file": None,
            "path": None,
            "line": 1,
            "snippet": "WARNING latency is high",
        }
    ]
    assert payload["classification_backend"] == {
        "provider_requested": "cybert",
        "provider_used": "cybert",
        "provider_status": "provider",
        "fallback_reason": None,
        "cache": {
            "status": "missing",
            "path": str(tmp_path / "missing-hf-cache"),
            "source": "HF_HUB_CACHE",
            "offline": {"enabled": False, "sources": []},
            "local_files_only": True,
        },
    }


def test_sidecar_classify_reports_quiet_cybert_fallback_metadata(monkeypatch, tmp_path):
    from tensor_grep.sidecar import _classify_payload

    class _ExplodingCybertBackend:
        def __init__(self) -> None:
            raise RuntimeError("triton offline")

    monkeypatch.setenv("TENSOR_GREP_CLASSIFY_PROVIDER", "cybert")
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "missing-hf-cache"))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_ExplodingCybertBackend),
    )

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json"],
        {"content": "WARNING latency is high\n"},
    )

    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    assert payload["classifications"][0]["label"] == "warn"
    assert payload["classification_backend"]["provider_requested"] == "cybert"
    assert payload["classification_backend"]["provider_used"] == "heuristic"
    assert payload["classification_backend"]["provider_status"] == "fallback"
    assert "RuntimeError: triton offline" in payload["classification_backend"]["fallback_reason"]
    assert payload["classification_backend"]["cache"]["status"] == "missing"
    assert payload["classification_backend"]["cache"]["offline"] == {
        "enabled": False,
        "sources": [],
    }


def test_sidecar_classify_suppresses_provider_stdout_stderr_noise(monkeypatch, tmp_path):
    from tensor_grep.sidecar import _classify_payload

    class _NoisyCybertBackend:
        def classify(self, lines):
            print("provider stdout noise")
            print("provider stderr noise", file=sys.stderr)
            return [{"label": "warn", "confidence": 0.77} for _line in lines]

    monkeypatch.setenv("TENSOR_GREP_CLASSIFY_PROVIDER", "cybert")
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "missing-hf-cache"))
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_NoisyCybertBackend),
    )

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json"],
        {"content": "WARNING latency is high\n"},
    )

    assert stderr == ""
    assert exit_code == 0
    assert "provider stdout noise" not in stdout
    assert "provider stderr noise" not in stdout
    payload = json.loads(stdout)
    assert payload["classifications"][0]["label"] == "warn"


def test_sidecar_classify_reports_hf_cache_and_offline_status(monkeypatch, tmp_path):
    from tensor_grep.sidecar import _classify_payload

    class _CybertBackend:
        def classify(self, lines):
            return [{"label": "warn", "confidence": 0.77} for _line in lines]

    cache_dir = tmp_path / "hf-cache"
    cache_dir.mkdir()
    monkeypatch.setenv("TENSOR_GREP_CLASSIFY_PROVIDER", "cybert")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_CACHE", str(cache_dir))
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_CybertBackend),
    )

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json"],
        {"content": "WARNING latency is high\n"},
    )

    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    assert payload["classification_backend"]["cache"] == {
        "status": "available",
        "path": str(cache_dir),
        "source": "HF_HUB_CACHE",
        "offline": {"enabled": True, "sources": ["HF_HUB_OFFLINE"]},
        "local_files_only": True,
    }


def test_python_cli_classify_json_flag_and_conflict(monkeypatch) -> None:
    from tensor_grep.cli.main import app

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    ok = CliRunner().invoke(app, ["classify", "--json", "--text", "CRITICAL OutOfMemoryError"])
    assert ok.exit_code == 0, ok.output
    payload = json.loads(ok.stdout)
    assert payload["classifications"][0]["label"] == "critical"

    conflict = CliRunner().invoke(
        app, ["classify", "--json", "--format", "text", "--text", "INFO ok"]
    )
    assert conflict.exit_code == 2
    assert "cannot be combined" in conflict.stderr

    same_json = CliRunner().invoke(
        app, ["classify", "--json", "--format", "json", "--text", "INFO ok"]
    )
    assert same_json.exit_code == 0, same_json.output
    assert json.loads(same_json.stdout)["classifications"][0]["label"] == "info"


def test_sidecar_heuristic_avoids_terror_false_positive_and_handles_end_of_options(
    monkeypatch, tmp_path
) -> None:
    from tensor_grep.backends.cybert_backend import CybertBackend
    from tensor_grep.sidecar import _classify_payload, _heuristic_classify_lines

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    lines = [
        "The policy aims to prevent terror",
        "FATAL out of descriptors",
        "CRITICAL OutOfMemoryError",
        "ValueError: invalid input",
        "connection_error during handshake",
    ]
    labels = [item["label"] for item in _heuristic_classify_lines(lines)]
    assert labels == ["info", "error", "critical", "error", "error"]
    assert CybertBackend()._heuristic_classify(lines) == _heuristic_classify_lines(lines)

    tricky_file = tmp_path / "--format=text"
    tricky_file.write_text("The policy aims to prevent terror\n", encoding="utf-8")
    stdout, stderr, exit_code = _classify_payload(
        ["--format", "json", "--max-lines", "10", "--", str(tricky_file)],
        None,
    )
    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    assert payload["classifications"][0]["label"] == "info"


def test_sidecar_and_human_fmt_preserve_line_alignment_after_cybert_filtering(
    monkeypatch, tmp_path
) -> None:
    from unittest.mock import MagicMock

    import numpy as np

    from tensor_grep.cli.formatters.human_fmt import format_classify_human
    from tensor_grep.sidecar import _classify_payload, _enrich_classifications

    mock_client = MagicMock()
    mock_client.is_server_live.return_value = True
    mock_client.is_server_ready.return_value = True
    mock_client.is_model_ready.return_value = True
    mock_result = MagicMock()
    mock_result.as_numpy.return_value = np.array([
        [-3.0, -2.0, -1.0],
        [0.0, 0.0, 0.9],
    ])
    mock_client.infer.return_value = mock_result

    fake_triton_http = types.ModuleType("tritonclient.http")
    fake_triton_http.InferenceServerClient = MagicMock(return_value=mock_client)  # type: ignore[attr-defined]
    fake_triton_http.InferInput = MagicMock()  # type: ignore[attr-defined]
    fake_triton = types.ModuleType("tritonclient")
    fake_triton.http = fake_triton_http  # type: ignore[attr-defined]

    monkeypatch.setenv("TENSOR_GREP_CLASSIFY_PROVIDER", "cybert")
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "missing-hf-cache"))
    monkeypatch.setitem(sys.modules, "tritonclient", fake_triton)
    monkeypatch.setitem(sys.modules, "tritonclient.http", fake_triton_http)

    # JSON output via _classify_payload: line 2 ("second"), no "line_index" leaked
    stdout, stderr, exit_code = _classify_payload(
        ["--format=json"],
        {"content": "first\nsecond\n"},
    )
    assert stderr == ""
    assert exit_code == 0
    payload = json.loads(stdout)
    assert len(payload["classifications"]) == 1
    item = payload["classifications"][0]
    assert item["line"] == 2
    assert item["snippet"] == "second"
    assert "line_index" not in item
    assert set(item.keys()) == {
        "label",
        "confidence",
        "file",
        "path",
        "line",
        "snippet",
        "anomaly_score",
        "typicality",
    }

    # Human format via _classify_payload: L2 ... second (NOT L1 ... first)
    human_stdout, human_stderr, human_exit = _classify_payload(
        ["--format=text"],
        {"content": "first\nsecond\n"},
    )
    assert human_stderr == ""
    assert human_exit == 0
    assert "L2:" in human_stdout
    assert "second" in human_stdout
    assert "L1:" not in human_stdout
    assert "first" not in human_stdout

    # Direct _enrich_classifications and format_classify_human with middle row filtered
    lines_3 = ["first\n", "second\n", "third\n"]
    sparse_results = [
        {"label": "info", "confidence": 0.9, "line_index": 0},
        {"label": "error", "confidence": 0.8, "line_index": 2},
    ]
    enriched_3 = _enrich_classifications(sparse_results, lines_3)
    assert [(entry["line"], entry["snippet"]) for entry in enriched_3] == [
        (1, "first"),
        (3, "third"),
    ]
    assert all("line_index" not in entry for entry in enriched_3)

    human_3 = format_classify_human(
        sparse_results,
        lines_3,
        {"truncated": False, "omitted_lines": 0},
    )
    assert "L1:" in human_3 and "first" in human_3
    assert "L3:" in human_3 and "third" in human_3
    assert "L2:" not in human_3 and "second" not in human_3

    # Entirely filtered batch -> []
    assert _enrich_classifications([], ["first\n", "second\n"]) == []
    assert (
        format_classify_human([], ["first\n", "second\n"], {"truncated": False, "omitted_lines": 0})
        == ""
    )

    # Fail closed on out-of-range line_index or unindexed excess count
    import pytest

    with pytest.raises(ValueError, match="does not match"):
        _enrich_classifications(
            [{"label": "info", "confidence": 0.9}, {"label": "warn", "confidence": 0.8}],
            ["only one\n"],
        )
    with pytest.raises(ValueError, match="out of range"):
        _enrich_classifications(
            [{"label": "info", "confidence": 0.9, "line_index": 5}],
            ["only one\n"],
        )
    with pytest.raises(ValueError, match="out of range"):
        format_classify_human(
            [{"label": "info", "confidence": 0.9, "line_index": True}],
            ["only one\n"],
            {"truncated": False, "omitted_lines": 0},
        )


def test_sidecar_and_python_cli_classify_gzip_parity(monkeypatch, tmp_path) -> None:
    from tensor_grep.cli.main import app
    from tensor_grep.sidecar import DEFAULT_CLASSIFY_MAX_LINES, _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    plain_path = tmp_path / "plain.log"
    gz_path = tmp_path / "plain.log.gz"
    plain_path.write_text("ERROR hello world\n", encoding="utf-8")
    gz_path.write_bytes(gzip.compress(b"ERROR hello world\n"))

    plain_stdout, plain_stderr, plain_exit = _classify_payload(
        ["--format=json", "--", str(plain_path)],
        None,
    )
    gz_stdout, gz_stderr, gz_exit = _classify_payload(
        ["--format=json", "--", str(gz_path)],
        None,
    )

    assert plain_exit == 0 and plain_stderr == ""
    assert gz_exit == 0 and gz_stderr == ""

    plain_payload = json.loads(plain_stdout)
    gz_payload = json.loads(gz_stdout)
    expected_budget = {
        "max_lines": DEFAULT_CLASSIFY_MAX_LINES,
        "total_lines": 1,
        "emitted_lines": 1,
        "omitted_lines": 0,
        "truncated": False,
    }
    assert plain_payload["line_budget"] == expected_budget
    assert gz_payload["line_budget"] == expected_budget
    assert len(gz_payload["classifications"]) == 1
    assert gz_payload["classifications"][0]["line"] == 1
    assert gz_payload["classifications"][0]["snippet"] == "ERROR hello world"
    assert gz_payload["classifications"][0]["label"] == "error"
    assert gz_payload["classifications"][0]["label"] == plain_payload["classifications"][0]["label"]
    assert (
        gz_payload["classifications"][0]["snippet"]
        == plain_payload["classifications"][0]["snippet"]
    )

    cli_result = CliRunner().invoke(app, ["classify", "--format", "json", "--", str(gz_path)])
    assert cli_result.exit_code == 0, cli_result.stderr
    cli_payload = json.loads(cli_result.stdout)
    assert cli_payload["line_budget"] == expected_budget
    assert len(cli_payload["classifications"]) == 1
    assert cli_payload["classifications"][0]["line"] == 1
    assert cli_payload["classifications"][0]["snippet"] == "ERROR hello world"
    assert cli_payload["classifications"][0]["label"] == "error"


def test_sidecar_and_cli_classify_malformed_gzip_fails_cleanly(monkeypatch, tmp_path) -> None:
    from tensor_grep.cli.main import app
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    corrupt_path = tmp_path / "corrupt.log.gz"
    corrupt_path.write_bytes(b"\x1f\x8bnot-valid-gzip")

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json", "--", str(corrupt_path)],
        None,
    )
    assert stdout == ""
    assert exit_code == 1
    assert stderr.startswith("failed to read classify input:")

    cli_result = CliRunner().invoke(app, ["classify", "--format", "json", "--", str(corrupt_path)])
    assert cli_result.exit_code == 1
    assert cli_result.exception is None or isinstance(cli_result.exception, SystemExit)
    assert cli_result.stderr.startswith("failed to read classify input:")


def test_sidecar_and_cli_classify_missing_and_directory_fail_cleanly(monkeypatch, tmp_path) -> None:
    from tensor_grep.cli.main import app
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    missing_path = tmp_path / "missing.log"
    dir_path = tmp_path / "subdir"
    dir_path.mkdir()

    for bad_path in (missing_path, dir_path):
        stdout, stderr, exit_code = _classify_payload(
            ["--format=json", "--", str(bad_path)],
            None,
        )
        assert stdout == ""
        assert exit_code == 1
        assert stderr.startswith("failed to read classify input:")

    cli_dir = CliRunner().invoke(app, ["classify", "--format", "json", "--", str(dir_path)])
    assert cli_dir.exit_code == 1
    assert cli_dir.stderr.startswith("failed to read classify input:")


def test_classify_rejects_duplicate_indices_and_undersized_unindexed_payloads() -> None:
    import pytest

    from tensor_grep.cli.formatters.human_fmt import format_classify_human
    from tensor_grep.sidecar import _enrich_classifications

    dup_results = [
        {"label": "error", "confidence": 0.9, "line_index": 0},
        {"label": "warn", "confidence": 0.8, "line_index": 0},
    ]
    with pytest.raises(ValueError, match="duplicate"):
        _enrich_classifications(dup_results, ["first\n", "second\n"])
    with pytest.raises(ValueError, match="duplicate"):
        format_classify_human(
            dup_results,
            ["first\n", "second\n"],
            {"truncated": False, "omitted_lines": 0},
        )

    undersized_unindexed = [{"label": "error", "confidence": 0.9}]
    with pytest.raises(ValueError, match="does not match"):
        _enrich_classifications(undersized_unindexed, ["first\n", "second\n"])
    with pytest.raises(ValueError, match="does not match"):
        format_classify_human(
            undersized_unindexed,
            ["first\n", "second\n"],
            {"truncated": False, "omitted_lines": 0},
        )


def test_sidecar_and_cli_classify_gzip_streaming_stops_at_max_lines(monkeypatch, tmp_path) -> None:
    import gzip

    from tensor_grep.cli.main import app
    from tensor_grep.io.reader_fallback import FallbackReader
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    gz_path = tmp_path / "stream.log.gz"
    gz_path.write_bytes(gzip.compress(b"ERROR line 0\nINFO line 1\n"))

    consumed = {"count": 0}

    def _streaming_lines(self, _file_path: str):
        for idx in range(10_000):
            consumed["count"] += 1
            yield f"ERROR line {idx}\n"

    monkeypatch.setattr(FallbackReader, "read_lines", _streaming_lines)

    stdout, stderr, exit_code = _classify_payload(
        ["--format=json", "--max-lines=1", "--", str(gz_path)],
        None,
    )
    assert exit_code == 0, stderr
    assert consumed["count"] == 2
    payload = json.loads(stdout)
    assert len(payload["classifications"]) == 1
    assert payload["line_budget"]["truncated"] is True
    assert payload["line_budget"]["emitted_lines"] == 1

    consumed["count"] = 0
    cli_result = CliRunner().invoke(
        app, ["classify", "--format", "json", "--max-lines", "1", "--", str(gz_path)]
    )
    assert cli_result.exit_code == 0, cli_result.stderr
    assert consumed["count"] == 2
    cli_payload = json.loads(cli_result.stdout)
    assert len(cli_payload["classifications"]) == 1
    assert cli_payload["line_budget"]["truncated"] is True
    assert cli_payload["line_budget"]["emitted_lines"] == 1


def test_sidecar_and_cli_classify_tilde_expansion_and_empty_file_parity(
    monkeypatch, tmp_path
) -> None:
    import gzip

    from tensor_grep.cli.main import app
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    home_gz = tmp_path / "home_sample.log.gz"
    home_gz.write_bytes(gzip.compress(b"ERROR from home\n"))

    sc_out, sc_err, sc_rc = _classify_payload(
        ["--format=json", "--", "~/home_sample.log.gz"],
        None,
    )
    assert sc_rc == 0, sc_err
    sc_payload = json.loads(sc_out)
    assert sc_payload["classifications"][0]["snippet"] == "ERROR from home"
    assert sc_payload["classifications"][0]["file"] == str(home_gz.resolve())

    cli_res = CliRunner().invoke(
        app, ["classify", "--format", "json", "--", "~/home_sample.log.gz"]
    )
    assert cli_res.exit_code == 0, cli_res.stderr
    cli_payload = json.loads(cli_res.stdout)
    assert cli_payload["classifications"][0]["snippet"] == "ERROR from home"
    assert cli_payload["classifications"][0]["file"] == str(home_gz.resolve())

    empty_file = tmp_path / "empty.log"
    empty_file.write_text("", encoding="utf-8")
    sc_empty_out, sc_empty_err, sc_empty_rc = _classify_payload(
        ["--format=json", "--", str(empty_file)],
        None,
    )
    assert sc_empty_out == ""
    assert sc_empty_rc == 1
    assert "no content to classify (input is empty)" in sc_empty_err

    cli_empty = CliRunner().invoke(app, ["classify", "--format", "json", "--", str(empty_file)])
    assert cli_empty.exit_code == 1
    assert "no content to classify (input is empty)" in cli_empty.stderr


def test_sidecar_and_cli_classify_bounds_raw_gzip_bytes_before_line_materialization(
    monkeypatch, tmp_path
) -> None:
    import gzip

    from tensor_grep import sidecar
    from tensor_grep.cli.main import app

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    monkeypatch.setattr(sidecar, "_CLASSIFY_MAX_DECOMPRESSED_BYTES", 1024)

    # Positive control: 1020 raw CRLF bytes (<= 1024) succeeds.
    ok_gz = tmp_path / "ok_crlf.log.gz"
    ok_gz.write_bytes(gzip.compress(b"A\r\n" * 340))
    ok_out, ok_err, ok_rc = sidecar._classify_payload(
        ["--format=json", "--max-lines=0", "--", str(ok_gz)],
        None,
    )
    assert ok_rc == 0, ok_err
    assert len(json.loads(ok_out)["classifications"]) == 340

    # No-newline gzip (2048 raw bytes > 1024) must fail before materializing the full line.
    single_line_gz = tmp_path / "single_line.log.gz"
    single_line_gz.write_bytes(gzip.compress(b"A" * 2048))
    # CRLF gzip (1050 raw bytes > 1024, even though LF-normalized is 700 bytes <= 1024).
    crlf_over_gz = tmp_path / "crlf_over.log.gz"
    crlf_over_gz.write_bytes(gzip.compress(b"A\r\n" * 350))

    for bad_gz in (single_line_gz, crlf_over_gz):
        sc_out, sc_err, sc_rc = sidecar._classify_payload(
            ["--format=json", "--max-lines=0", "--", str(bad_gz)],
            None,
        )
        assert sc_out == ""
        assert sc_rc == 1
        assert sc_err.startswith("failed to read classify input:")
        assert "1024 bytes" in sc_err

        cli_res = CliRunner().invoke(
            app, ["classify", "--format", "json", "--max-lines", "0", "--", str(bad_gz)]
        )
        assert cli_res.exit_code == 1
        assert cli_res.stderr.startswith("failed to read classify input:")
        assert "1024 bytes" in cli_res.stderr


def test_c2_f19_bounded_classify_reports_lower_bound_metadata_when_stopped_before_eof(
    monkeypatch, tmp_path
) -> None:
    from tensor_grep.cli.main import app
    from tensor_grep.sidecar import _classify_payload

    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    five_line_gz = tmp_path / "five.log.gz"
    five_line_gz.write_bytes(
        gzip.compress("".join(f"INFO {i}\n" for i in range(5)).encode("utf-8"))
    )
    expected_gz_budget = {
        "max_lines": 1,
        "total_lines": None,
        "emitted_lines": 1,
        "omitted_lines": None,
        "truncated": True,
        "total_lines_exact": False,
        "min_total_lines": 2,
        "min_omitted_lines": 1,
    }

    sc_out, sc_err, sc_rc = _classify_payload(
        ["--format=json", "--max-lines=1", "--", str(five_line_gz)],
        None,
    )
    assert sc_rc == 0, sc_err
    assert json.loads(sc_out)["line_budget"] == expected_gz_budget

    cli_json = CliRunner().invoke(
        app, ["classify", "--format", "json", "--max-lines", "1", "--", str(five_line_gz)]
    )
    assert cli_json.exit_code == 0, cli_json.stderr
    assert json.loads(cli_json.stdout)["line_budget"] == expected_gz_budget

    sc_txt_out, sc_txt_err, sc_txt_rc = _classify_payload(
        ["--format=text", "--max-lines=1", "--", str(five_line_gz)],
        None,
    )
    assert sc_txt_rc == 0, sc_txt_err
    assert sc_txt_out.rstrip("\r\n").endswith(
        "... (at least 1 more line omitted; pass --max-lines 0 for all)"
    )

    cli_txt = CliRunner().invoke(
        app, ["classify", "--format", "text", "--max-lines", "1", "--", str(five_line_gz)]
    )
    assert cli_txt.exit_code == 0, cli_txt.stderr
    assert cli_txt.stdout.rstrip("\r\n").endswith(
        "... (at least 1 more line omitted; pass --max-lines 0 for all)"
    )

    plain_1005 = tmp_path / "plain_1005.log"
    plain_1005.write_text("".join(f"INFO {i}\n" for i in range(1005)), encoding="utf-8")

    for fmt_out in (
        json.loads(
            _classify_payload(["--format=json", "--max-lines=1", "--", str(plain_1005)], None)[0]
        ),
        json.loads(
            CliRunner()
            .invoke(
                app, ["classify", "--format", "json", "--max-lines", "1", "--", str(plain_1005)]
            )
            .stdout
        ),
    ):
        budget = fmt_out["line_budget"]
        assert budget["total_lines"] is None
        assert budget["omitted_lines"] is None
        assert budget["truncated"] is True
        assert budget["total_lines_exact"] is False
        assert budget["min_total_lines"] == 1001
        assert budget["min_omitted_lines"] == 1000

    sc_plain_txt, sc_plain_err, sc_plain_rc = _classify_payload(
        ["--format=text", "--max-lines=1", "--", str(plain_1005)],
        None,
    )
    assert sc_plain_rc == 0, sc_plain_err
    assert sc_plain_txt.rstrip("\r\n").endswith(
        "... (at least 1000 more lines omitted; pass --max-lines 0 for all)"
    )

    cli_plain_txt = CliRunner().invoke(
        app, ["classify", "--format", "text", "--max-lines", "1", "--", str(plain_1005)]
    )
    assert cli_plain_txt.exit_code == 0, cli_plain_txt.stderr
    assert cli_plain_txt.stdout.rstrip("\r\n").endswith(
        "... (at least 1000 more lines omitted; pass --max-lines 0 for all)"
    )

    # Exact-EOF controls
    one_line_gz = tmp_path / "one.log.gz"
    one_line_gz.write_bytes(gzip.compress(b"INFO 0\n"))
    one_sc_out, one_sc_err, one_sc_rc = _classify_payload(
        ["--format=json", "--max-lines=1", "--", str(one_line_gz)],
        None,
    )
    assert one_sc_rc == 0, one_sc_err
    one_budget = json.loads(one_sc_out)["line_budget"]
    assert one_budget["total_lines"] == 1
    assert one_budget["omitted_lines"] == 0
    assert one_budget["truncated"] is False
    assert "total_lines_exact" not in one_budget

    one_cli = CliRunner().invoke(
        app, ["classify", "--format", "json", "--max-lines", "1", "--", str(one_line_gz)]
    )
    assert one_cli.exit_code == 0, one_cli.stderr
    assert json.loads(one_cli.stdout)["line_budget"] == one_budget

    all_sc_out, all_sc_err, all_sc_rc = _classify_payload(
        ["--format=json", "--max-lines=0", "--", str(five_line_gz)],
        None,
    )
    assert all_sc_rc == 0, all_sc_err
    all_budget = json.loads(all_sc_out)["line_budget"]
    assert all_budget["total_lines"] == 5
    assert all_budget["omitted_lines"] == 0
    assert all_budget["truncated"] is False
    assert "total_lines_exact" not in all_budget

    all_cli = CliRunner().invoke(
        app, ["classify", "--format", "json", "--max-lines", "0", "--", str(five_line_gz)]
    )
    assert all_cli.exit_code == 0, all_cli.stderr
    assert json.loads(all_cli.stdout)["line_budget"] == all_budget
