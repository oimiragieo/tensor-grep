import math
from unittest.mock import MagicMock, patch

import numpy as np
import pytest


def test_search_surfaces_heuristic_fallback_reason(tmp_path):
    """Audit HIGH: search() swallowed classify() failures with a bare `except Exception`
    and returned keyword-heuristic matches labeled as real CyBERT output
    (routing_reason='nlp_cybert', fallback_reason=None) — a silent engine downgrade. When
    the CyBERT provider is unavailable it must surface the swap: a distinct routing_reason
    plus a non-empty fallback_reason. (tritonclient is not installed in the test env, so the
    classifier degrades to the keyword heuristic naturally.)"""
    from tensor_grep.backends.cybert_backend import CybertBackend
    from tensor_grep.core.config import SearchConfig

    log = tmp_path / "app.log"
    log.write_text("this is an error line\nall good here\n", encoding="utf-8")

    result = CybertBackend().search(str(log), "error", config=SearchConfig())

    assert result.routing_reason == "nlp_cybert_heuristic_fallback"
    assert result.fallback_reason


class TestCybertBackend:
    @patch.dict(
        "sys.modules",
        {
            "numpy": MagicMock(),
            "transformers": MagicMock(),
            "tritonclient": MagicMock(),
            "tritonclient.http": MagicMock(),
        },
    )
    def test_should_report_unavailable_when_triton_model_is_not_ready(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = False
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend

        assert CybertBackend().is_available() is False

    @patch.dict(
        "sys.modules",
        {
            "numpy": MagicMock(),
            "transformers": MagicMock(),
            "tritonclient": MagicMock(),
            "tritonclient.http": MagicMock(),
        },
    )
    def test_should_report_available_when_triton_model_is_ready(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend

        assert CybertBackend().is_available() is True

        client_kwargs = httpclient.InferenceServerClient.call_args.kwargs
        assert client_kwargs["url"] == "localhost:8000"
        assert client_kwargs.get("network_timeout") == 5.0
        assert client_kwargs.get("connection_timeout") == 5.0

    @patch.dict(
        "sys.modules",
        {
            "numpy": MagicMock(),
            "transformers": MagicMock(),
            "tritonclient": MagicMock(),
            "tritonclient.http": MagicMock(),
        },
    )
    def test_should_use_configured_triton_timeout_when_env_var_set(self, monkeypatch):
        monkeypatch.setenv("TENSOR_GREP_TRITON_TIMEOUT_SECONDS", "12.5")

        import tritonclient.http as httpclient

        from tensor_grep.backends.cybert_backend import _create_triton_http_client

        httpclient.InferenceServerClient.return_value = MagicMock()
        _create_triton_http_client("localhost:8000")

        client_kwargs = httpclient.InferenceServerClient.call_args.kwargs
        assert client_kwargs["url"] == "localhost:8000"
        assert client_kwargs.get("network_timeout") == 12.5
        assert client_kwargs.get("connection_timeout") == 12.5

    @pytest.mark.parametrize(
        ("raw_timeout", "expected_timeout"),
        [
            pytest.param("-1", 0.0, id="negative-clamps-to-zero"),
            pytest.param("", None, id="empty-string-falls-back-to-default"),
            pytest.param("not-a-number", None, id="non-numeric-falls-back-to-default"),
            pytest.param("inf", float("inf"), id="infinity-is-accepted"),
        ],
    )
    def test_should_handle_triton_timeout_env_var_edge_cases(
        self, monkeypatch, raw_timeout, expected_timeout
    ):
        monkeypatch.setenv("TENSOR_GREP_TRITON_TIMEOUT_SECONDS", raw_timeout)

        from tensor_grep.backends.cybert_backend import (
            _DEFAULT_TRITON_TIMEOUT_SECONDS,
            _get_triton_timeout_seconds,
        )

        timeout_seconds = _get_triton_timeout_seconds()
        if expected_timeout is None:
            assert timeout_seconds == _DEFAULT_TRITON_TIMEOUT_SECONDS
            return

        if math.isinf(expected_timeout):
            assert math.isinf(timeout_seconds)
            return

        assert timeout_seconds == expected_timeout

    @patch(
        "tensor_grep.backends.cybert_backend._has_cybert_runtime_dependencies", return_value=False
    )
    def test_should_report_unavailable_when_runtime_dependencies_are_missing(self, _mock_has_deps):
        from tensor_grep.backends.cybert_backend import CybertBackend

        assert CybertBackend().is_available() is False

    @patch.dict(
        "sys.modules",
        {
            "numpy": MagicMock(),
            "transformers": MagicMock(),
            "tritonclient": MagicMock(),
            "tritonclient.http": MagicMock(),
        },
    )
    def test_should_report_unavailable_when_triton_client_creation_fails(self):
        import tritonclient.http as httpclient

        httpclient.InferenceServerClient.side_effect = RuntimeError("connection refused")

        from tensor_grep.backends.cybert_backend import CybertBackend

        assert CybertBackend().is_available() is False

    @patch.dict(
        "sys.modules",
        {
            "numpy": MagicMock(),
            "transformers": MagicMock(),
            "tritonclient": MagicMock(),
            "tritonclient.http": MagicMock(),
        },
    )
    def test_should_report_unavailable_when_triton_server_is_not_live(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = False
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend

        assert CybertBackend().is_available() is False

    def test_should_inherit_compute_backend_protocol(self):
        from tensor_grep.backends.base import ComputeBackend
        from tensor_grep.backends.cybert_backend import CybertBackend

        assert ComputeBackend in CybertBackend.__mro__

    @patch.dict("sys.modules", {"transformers": MagicMock()})
    def test_should_tokenize_log_lines(self):
        import transformers

        mock_tokenizer = MagicMock()
        mock_instance = MagicMock()
        mock_instance.return_value = {"input_ids": [[1, 2, 3]]}
        mock_tokenizer.from_pretrained.return_value = mock_instance
        transformers.AutoTokenizer = mock_tokenizer

        from tensor_grep.backends.cybert_backend import tokenize

        tokens = tokenize(["test line"])
        assert "input_ids" in tokens

    @patch.dict("sys.modules", {"transformers": MagicMock()})
    def test_tokenize_should_honor_huggingface_offline_cache_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hf-cache"))

        import transformers

        mock_tokenizer = MagicMock()
        mock_instance = MagicMock()
        mock_instance.return_value = {"input_ids": [[1, 2, 3]]}
        mock_tokenizer.from_pretrained.return_value = mock_instance
        transformers.AutoTokenizer = mock_tokenizer

        from tensor_grep.backends.cybert_backend import tokenize

        tokens = tokenize(["test line"])

        assert "input_ids" in tokens
        mock_tokenizer.from_pretrained.assert_called_once_with(
            "bert-base-uncased",
            cache_dir=str(tmp_path / "hf-cache"),
            local_files_only=True,
        )

    @patch.dict("sys.modules", {"transformers": MagicMock()})
    def test_tokenize_should_fallback_when_offline_cache_is_missing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hf-cache"))

        import transformers

        mock_tokenizer = MagicMock()
        mock_tokenizer.from_pretrained.side_effect = OSError("cache miss")
        transformers.AutoTokenizer = mock_tokenizer

        from tensor_grep.backends.cybert_backend import tokenize

        tokens = tokenize(["0"])

        assert "input_ids" in tokens
        assert len(tokens["input_ids"]) == 1
        mock_tokenizer.from_pretrained.assert_called_once_with(
            "bert-base-uncased",
            cache_dir=str(tmp_path / "hf-cache"),
            local_files_only=True,
        )

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_should_classify_with_model_output(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        httpclient.InferenceServerClient.return_value = mock_client

        mock_result = MagicMock()

        # 1 log line, 3 classes (e.g., info, warn, err)
        mock_result.as_numpy.return_value = np.array([[0.1, 0.8, 0.1]])
        mock_client.infer.return_value = mock_result

        from tensor_grep.backends.cybert_backend import CybertBackend

        backend = CybertBackend()
        results = backend.classify(["test line"])

        assert len(results) == 1
        assert results[0]["label"] == "warn"  # index 1 has highest prob 0.8
        assert results[0]["confidence"] == 0.8

        client_kwargs = httpclient.InferenceServerClient.call_args.kwargs
        assert client_kwargs["url"] == "localhost:8000"
        assert client_kwargs.get("network_timeout") == 5.0
        assert client_kwargs.get("connection_timeout") == 5.0

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_should_filterConfidence_when_nlpThresholdSet(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        httpclient.InferenceServerClient.return_value = mock_client

        mock_result = MagicMock()

        mock_result.as_numpy.return_value = np.array([
            [0.1, 0.9, 0.0],  # High confidence
            [0.4, 0.4, 0.2],  # Low confidence
        ])
        mock_client.infer.return_value = mock_result

        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        backend = CybertBackend()

        # Test default (no threshold filters)
        results = backend.classify(["good line", "vague line"])
        assert len(results) == 2

        # Test with high confidence threshold
        # We'll map something like `max_count` or a new flag to represent threshold
        # But wait, there is no confidence threshold flag yet in SearchConfig
        # I will just pass an imaginary attribute `nlp_threshold` which I will add to config
        config = SearchConfig()
        config.nlp_threshold = 0.5

        results_filtered = backend.classify(["good line", "vague line"], config=config)
        assert len(results_filtered) == 1
        assert results_filtered[0]["confidence"] >= 0.5

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_should_raise_when_inference_fails(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        mock_client.infer.side_effect = RuntimeError("server unavailable")
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend

        backend = CybertBackend()
        with pytest.raises(RuntimeError, match="CyBERT inference failed"):
            backend.classify(["test line"])

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_should_use_heuristic_fallback_before_tokenization_when_triton_unavailable(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = False
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends import cybert_backend
        from tensor_grep.backends.cybert_backend import CybertBackend

        with patch.object(
            cybert_backend,
            "tokenize",
            side_effect=AssertionError("tokenizer should not run when Triton is unavailable"),
        ):
            results = CybertBackend().classify(["ERROR database failed"])

        assert results == [{"label": "error", "confidence": 0.95}]

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_classify_with_metadata_reports_provider_fallback_before_tokenization(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = False
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends import cybert_backend
        from tensor_grep.backends.cybert_backend import CybertBackend

        with patch.object(
            cybert_backend,
            "tokenize",
            side_effect=AssertionError("tokenizer should not run when Triton is unavailable"),
        ):
            results, metadata = CybertBackend().classify_with_metadata(["ERROR database failed"])

        assert results == [{"label": "error", "confidence": 0.95}]
        assert metadata == {
            "provider_used": "heuristic",
            "provider_status": "fallback",
            "fallback_reason": "Triton model is not ready",
        }

    def test_should_use_heuristic_fallback_when_triton_missing(self):
        from tensor_grep.backends.cybert_backend import CybertBackend

        backend = CybertBackend()
        lines = [
            "2026-03-01 [INFO] startup completed",
            "2026-03-01 [WARNING] memory usage is high",
            "2026-03-01 [ERROR] database connection timeout",
            "fatal exception: cannot allocate memory",
        ]

        # Call heuristic classifier directly to keep this test deterministic
        # even in environments where tritonclient is installed but no Triton server is running.
        results = backend._heuristic_classify(lines)
        labels = [r["label"] for r in results]

        assert labels.count("error") >= 2
        assert "warn" in labels

    def test_should_return_search_result_with_nlp_routing_metadata(self, tmp_path):
        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        log_path = tmp_path / "nlp.log"
        log_path.write_text("warning: latency is high\ninfo: startup ok\n", encoding="utf-8")

        backend = CybertBackend()
        # search() consumes classify_with_metadata (results + provider metadata) so it can
        # surface a fallback signal; here the CyBERT model succeeds (provider_status=provider)
        # so no fallback is reported and routing_reason stays "nlp_cybert".
        with patch.object(
            backend,
            "classify_with_metadata",
            return_value=(
                [
                    {"label": "warn", "confidence": 0.85},
                    {"label": "info", "confidence": 0.20},
                ],
                {"provider_used": "cybert", "provider_status": "provider", "fallback_reason": None},
            ),
        ):
            result = backend.search(
                str(log_path),
                pattern="classify warnings",
                config=SearchConfig(nlp_threshold=0.5),
            )

        assert result.total_matches == 1
        assert result.total_files == 1
        assert result.matched_file_paths == [str(log_path)]
        assert result.match_counts_by_file == {str(log_path): 1}
        assert result.routing_backend == "CybertBackend"
        assert result.routing_reason == "nlp_cybert"
        assert result.fallback_reason is None
        assert result.matches[0].line_number == 1
        assert result.matches[0].text == "[warn 0.850] warning: latency is high"

    def test_tokenize_ignores_planted_cwd_vocab_txt(self, monkeypatch, tmp_path):
        import types

        (tmp_path / "vocab.txt").write_text("planted-attacker-vocab\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("TG_CYBERT_VOCAB_PATH", raising=False)

        subword_calls = []

        def _forbidden_subword_tokenize(*args, **kwargs):
            subword_calls.append((args, kwargs))
            raise AssertionError("subword_tokenize must not read CWD vocab.txt")

        def _fake_series(lines):
            return lines

        fake_cudf = types.ModuleType("cudf")
        fake_cudf.Series = _fake_series  # type: ignore[attr-defined]
        fake_cudf_core = types.ModuleType("cudf.core")
        fake_subword_mod = types.ModuleType("cudf.core.subword_tokenize")
        fake_subword_mod.subword_tokenize = _forbidden_subword_tokenize  # type: ignore[attr-defined]
        fake_cudf.core = fake_cudf_core  # type: ignore[attr-defined]
        fake_cudf_core.subword_tokenize = fake_subword_mod  # type: ignore[attr-defined]

        mock_tokenizer = MagicMock()
        mock_instance = MagicMock()
        mock_instance.return_value = {"input_ids": [[7, 8, 9]]}
        mock_tokenizer.from_pretrained.return_value = mock_instance
        fake_transformers = types.ModuleType("transformers")
        fake_transformers.AutoTokenizer = mock_tokenizer  # type: ignore[attr-defined]

        with patch.dict(
            "sys.modules",
            {
                "cudf": fake_cudf,
                "cudf.core": fake_cudf_core,
                "cudf.core.subword_tokenize": fake_subword_mod,
                "transformers": fake_transformers,
            },
        ):
            from tensor_grep.backends.cybert_backend import tokenize

            tokens = tokenize(["test line"])

        assert subword_calls == []
        assert tokens == {"input_ids": [[7, 8, 9]]}

    def test_tokenize_uses_explicit_tg_cybert_vocab_path_file_only(self, monkeypatch, tmp_path):
        import types

        vocab_file = tmp_path / "vocab.txt"
        vocab_file.write_text("[PAD]\n[UNK]\n", encoding="utf-8")

        subword_calls = []

        def _fake_subword_tokenize(series, vocab_path, **_kwargs):
            subword_calls.append((series, vocab_path))
            return types.SimpleNamespace(input_ids=types.SimpleNamespace(values_host=[[42, 43]]))

        def _fake_series(lines):
            return lines

        fake_cudf = types.ModuleType("cudf")
        fake_cudf.Series = _fake_series  # type: ignore[attr-defined]
        fake_cudf_core = types.ModuleType("cudf.core")
        fake_subword_mod = types.ModuleType("cudf.core.subword_tokenize")
        fake_subword_mod.subword_tokenize = _fake_subword_tokenize  # type: ignore[attr-defined]
        fake_cudf.core = fake_cudf_core  # type: ignore[attr-defined]
        fake_cudf_core.subword_tokenize = fake_subword_mod  # type: ignore[attr-defined]

        mock_tokenizer = MagicMock()
        mock_instance = MagicMock()
        mock_instance.return_value = {"input_ids": [[99]]}
        mock_tokenizer.from_pretrained.return_value = mock_instance
        fake_transformers = types.ModuleType("transformers")
        fake_transformers.AutoTokenizer = mock_tokenizer  # type: ignore[attr-defined]

        with patch.dict(
            "sys.modules",
            {
                "cudf": fake_cudf,
                "cudf.core": fake_cudf_core,
                "cudf.core.subword_tokenize": fake_subword_mod,
                "transformers": fake_transformers,
            },
        ):
            from tensor_grep.backends.cybert_backend import tokenize

            # Directory path must not be passed to subword_tokenize.
            monkeypatch.setenv("TG_CYBERT_VOCAB_PATH", str(tmp_path))
            dir_tokens = tokenize(["test line"])
            assert subword_calls == []
            assert dir_tokens == {"input_ids": [[99]]}

            # Existing regular file configured via TG_CYBERT_VOCAB_PATH is used.
            monkeypatch.setenv("TG_CYBERT_VOCAB_PATH", str(vocab_file))
            file_tokens = tokenize(["test line"])
            assert len(subword_calls) == 1
            assert subword_calls[0][1] == str(vocab_file)
            assert file_tokens == {"input_ids": [[42, 43]]}
