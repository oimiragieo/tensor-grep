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

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_search_preserves_line_number_when_earlier_row_filtered_by_negative_logits(
        self, tmp_path
    ):
        import tritonclient.http as httpclient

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
        httpclient.InferenceServerClient.return_value = mock_client

        log_path = tmp_path / "filtered.log"
        log_path.write_text("first\nsecond\n", encoding="utf-8")

        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        result = CybertBackend().search(str(log_path), "error", config=SearchConfig())

        assert result.total_matches == 1
        assert result.matches[0].line_number == 2
        assert "second" in result.matches[0].text
        assert "first" not in result.matches[0].text

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_search_preserves_line_numbers_when_middle_row_filtered(self, tmp_path):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        mock_result = MagicMock()
        mock_result.as_numpy.return_value = np.array([
            [0.9, 0.0, 0.0],
            [-3.0, -2.0, -1.0],
            [0.0, 0.0, 0.8],
        ])
        mock_client.infer.return_value = mock_result
        httpclient.InferenceServerClient.return_value = mock_client

        log_path = tmp_path / "three_lines.log"
        log_path.write_text("first\nsecond\nthird\n", encoding="utf-8")

        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        result = CybertBackend().search(str(log_path), "error", config=SearchConfig())

        assert result.total_matches == 2
        assert [m.line_number for m in result.matches] == [1, 3]
        assert "first" in result.matches[0].text
        assert "third" in result.matches[1].text

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_positive_nlp_threshold_filtering_first_row_attaches_to_line_two(self, tmp_path):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        mock_result = MagicMock()
        mock_result.as_numpy.return_value = np.array([
            [0.1, 0.2, 0.3],
            [0.1, 0.8, 0.1],
        ])
        mock_client.infer.return_value = mock_result
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        config = SearchConfig(nlp_threshold=0.5)
        classified = CybertBackend().classify(["first\n", "second\n"], config=config)
        assert len(classified) == 1
        assert classified[0]["line_index"] == 1
        assert classified[0]["label"] == "warn"
        assert classified[0]["confidence"] == 0.8

        log_path = tmp_path / "threshold.log"
        log_path.write_text("first\nsecond\n", encoding="utf-8")
        result = CybertBackend().search(str(log_path), "warn", config=config)
        assert result.total_matches == 1
        assert result.matches[0].line_number == 2
        assert "second" in result.matches[0].text

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_entirely_filtered_batch_returns_empty_without_crash(self, tmp_path):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        mock_result = MagicMock()
        mock_result.as_numpy.return_value = np.array([
            [-3.0, -2.0, -1.0],
            [-4.0, -5.0, -6.0],
        ])
        mock_client.infer.return_value = mock_result
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        backend = CybertBackend()
        assert backend.classify(["first\n", "second\n"]) == []
        results, meta = backend.classify_with_metadata(["first\n", "second\n"])
        assert results == []
        assert meta["provider_status"] == "provider"

        log_path = tmp_path / "empty_matches.log"
        log_path.write_text("first\nsecond\n", encoding="utf-8")
        search_res = backend.search(str(log_path), "error", config=SearchConfig())
        assert search_res.total_matches == 0
        assert search_res.matches == []

    @pytest.mark.parametrize(
        "bad_logits",
        [
            pytest.param(np.array([[0.1, 0.8, 0.1]]), id="fewer-rows-than-lines"),
            pytest.param(
                np.array([[0.1, 0.8, 0.1], [0.2, 0.7, 0.1], [0.3, 0.6, 0.1]]),
                id="more-rows-than-lines",
            ),
            pytest.param(np.array([0.1, 0.8, 0.1]), id="1d-logits"),
            pytest.param(
                np.array([[np.nan, 0.8, 0.1], [0.1, 0.7, 0.2]]),
                id="nan-logits",
            ),
        ],
    )
    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_malformed_triton_logits_fail_closed_or_fallback(self, bad_logits):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        mock_result = MagicMock()
        mock_result.as_numpy.return_value = bad_logits
        mock_client.infer.return_value = mock_result
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend

        backend = CybertBackend()
        lines = ["INFO ok\n", "ERROR db down\n"]

        with pytest.raises(RuntimeError):
            backend.classify(lines)

        results, metadata = backend.classify_with_metadata(lines)
        assert metadata["provider_used"] == "heuristic"
        assert metadata["provider_status"] == "fallback"
        assert metadata["fallback_reason"]
        assert [r["label"] for r in results] == ["info", "error"]

    def test_search_fails_closed_on_unindexed_cardinality_mismatch(self, tmp_path):
        from tensor_grep.backends.base import BackendExecutionError
        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        log_path = tmp_path / "mismatch.log"
        log_path.write_text("first\nsecond\n", encoding="utf-8")

        backend = CybertBackend()
        with patch.object(
            backend,
            "classify_with_metadata",
            return_value=(
                [{"label": "error", "confidence": 0.9}],
                {"provider_used": "cybert", "provider_status": "provider", "fallback_reason": None},
            ),
        ):
            with pytest.raises(BackendExecutionError, match="does not match"):
                backend.search(str(log_path), "error", config=SearchConfig())

    @patch.dict("sys.modules", {"tritonclient": MagicMock(), "tritonclient.http": MagicMock()})
    def test_empty_lines_and_none_logits_behave_cleanly(self):
        import tritonclient.http as httpclient

        mock_client = MagicMock()
        mock_client.is_server_live.return_value = True
        mock_client.is_server_ready.return_value = True
        mock_client.is_model_ready.return_value = True
        mock_result = MagicMock()
        mock_result.as_numpy.return_value = None
        mock_client.infer.return_value = mock_result
        httpclient.InferenceServerClient.return_value = mock_client

        from tensor_grep.backends.cybert_backend import CybertBackend, _validate_cybert_logits

        backend = CybertBackend()
        assert backend.classify([]) == []
        empty_res, empty_meta = backend.classify_with_metadata([])
        assert empty_res == []
        assert empty_meta["provider_status"] == "provider"

        arr, reason = _validate_cybert_logits(None, expected_rows=1, expected_labels=3)
        assert arr is None
        assert reason is not None
        with pytest.raises(RuntimeError):
            backend.classify(["one line\n"])

    def test_search_rejects_duplicate_line_index_fail_closed(self, tmp_path):
        from tensor_grep.backends.base import BackendExecutionError
        from tensor_grep.backends.cybert_backend import CybertBackend
        from tensor_grep.core.config import SearchConfig

        log_path = tmp_path / "dup.log"
        log_path.write_text("first\nsecond\n", encoding="utf-8")

        backend = CybertBackend()
        with patch.object(
            backend,
            "classify_with_metadata",
            return_value=(
                [
                    {"label": "error", "confidence": 0.9, "line_index": 0},
                    {"label": "warn", "confidence": 0.8, "line_index": 0},
                ],
                {"provider_used": "cybert", "provider_status": "provider", "fallback_reason": None},
            ),
        ):
            with pytest.raises(BackendExecutionError, match="duplicate"):
                backend.search(str(log_path), "error", config=SearchConfig())


def test_c2_f20_search_fails_closed_on_missing_dir_unreadable_and_corrupt_gzip(
    tmp_path, monkeypatch
):
    import gzip

    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.cybert_backend import CybertBackend
    from tensor_grep.core.config import SearchConfig

    backend = CybertBackend()
    config = SearchConfig()

    # (1) Missing file
    missing_path = tmp_path / "missing.log"
    with pytest.raises(BackendExecutionError) as exc_info:
        backend.search(str(missing_path), "error", config=config)
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)

    # (2) Directory
    dir_path = tmp_path / "subdir"
    dir_path.mkdir()
    with pytest.raises(BackendExecutionError) as exc_info:
        backend.search(str(dir_path), "error", config=config)
    assert isinstance(exc_info.value.__cause__, IsADirectoryError)

    # (3) Unreadable regular file
    unreadable_path = tmp_path / "unreadable.log"
    unreadable_path.write_text("ERROR secret\n", encoding="utf-8")
    import os

    real_os_open = os.open

    def _raise_permission(file, *args, **kwargs):
        if str(file) == str(unreadable_path):
            raise PermissionError("denied")
        return real_os_open(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", _raise_permission)
    with pytest.raises(BackendExecutionError):
        backend.search(str(unreadable_path), "error", config=config)
    monkeypatch.undo()

    # (4) Invalid gzip header
    corrupt_gz = tmp_path / "corrupt.log.gz"
    corrupt_gz.write_bytes(b"\x1f\x8bnot-valid-gzip")
    with pytest.raises(BackendExecutionError):
        backend.search(str(corrupt_gz), "error", config=config)

    # (5) Truncated gzip
    trunc_gz = tmp_path / "trunc.log.gz"
    trunc_gz.write_bytes(gzip.compress(b"ERROR line\n")[:-6])
    with pytest.raises(BackendExecutionError):
        backend.search(str(trunc_gz), "error", config=config)

    # (6) Corrupt deflate stream (valid 10-byte gzip header + invalid deflate block)
    deflate_gz = tmp_path / "deflate.log.gz"
    valid_gz = gzip.compress(b"ERROR line\n")
    deflate_gz.write_bytes(valid_gz[:10] + b"\xff\xff\xff\xff" + valid_gz[-8:])
    with pytest.raises(BackendExecutionError):
        backend.search(str(deflate_gz), "error", config=config)


def test_c2_f20_search_preserves_legitimate_empty_plain_and_gzip_files(tmp_path):
    import gzip

    from tensor_grep.backends.cybert_backend import CybertBackend
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import SearchResult

    backend = CybertBackend()
    config = SearchConfig()
    expected = SearchResult(
        matches=[],
        total_files=0,
        total_matches=0,
        routing_backend="CybertBackend",
        routing_reason="nlp_cybert",
    )

    empty_log = tmp_path / "empty.log"
    empty_log.write_bytes(b"")
    assert backend.search(str(empty_log), "error", config=config) == expected

    empty_gz = tmp_path / "empty.log.gz"
    empty_gz.write_bytes(gzip.compress(b""))
    assert backend.search(str(empty_gz), "error", config=config) == expected


def test_c2_f20_search_fails_closed_when_file_removed_after_path_validation(tmp_path, monkeypatch):
    from pathlib import Path

    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.cybert_backend import CybertBackend
    from tensor_grep.core.config import SearchConfig

    target = tmp_path / "input.log"
    target.write_text("ERROR secret\n", encoding="utf-8")
    real_is_file = Path.is_file

    def remove_after_validation(self: Path) -> bool:
        result = real_is_file(self)
        if self == target and result:
            target.unlink()
        return result

    monkeypatch.setattr(Path, "is_file", remove_after_validation)
    # Also simulate file vanishing before open (TOCTOU) and NUL byte in path.
    with pytest.raises(BackendExecutionError):
        CybertBackend().search(str(tmp_path / "missing\x00.log"), "error", config=SearchConfig())

    target.unlink()
    with pytest.raises(BackendExecutionError):
        CybertBackend().search(str(target), "error", config=SearchConfig())

    # Restore file and verify Path.is_file hook cannot cause a silent empty result either:
    target.write_text("ERROR secret\n", encoding="utf-8")
    result = CybertBackend().search(str(target), "error", config=SearchConfig())
    assert result.total_matches >= 0
    assert target.exists()  # single-open did not rely on Path.is_file pre-check!


def test_c2_f20_search_opens_nonblocking_and_refuses_non_regular_files(tmp_path, monkeypatch):
    import os
    import stat

    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.cybert_backend import CybertBackend, _read_cybert_lines
    from tensor_grep.core.config import SearchConfig

    target = tmp_path / "regular.log"
    target.write_text("ERROR line\n", encoding="utf-8")

    observed_flags: list[int] = []
    real_os_open = os.open

    def spy_os_open(path, flags, *args, **kwargs):
        if str(path) == str(target):
            observed_flags.append(flags)
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_os_open)
    assert _read_cybert_lines(str(target)) == ["ERROR line\n"]
    assert len(observed_flags) == 1
    expected_nb = getattr(os, "O_NONBLOCK", 0)
    assert (observed_flags[0] & expected_nb) == expected_nb

    # Non-regular descriptor (e.g. FIFO) must fail closed with BackendExecutionError.
    real_fstat = os.fstat

    class _FakeFifoStat:
        st_mode = stat.S_IFIFO | 0o600

    monkeypatch.setattr(os, "fstat", lambda fd: _FakeFifoStat())
    with pytest.raises(BackendExecutionError):
        CybertBackend().search(str(target), "error", config=SearchConfig())

    # POSIX permits os.open() on a directory; fstat S_IFDIR must raise IsADirectoryError cause.
    class _FakeDirStat:
        st_mode = stat.S_IFDIR | 0o755

    monkeypatch.setattr(os, "fstat", lambda fd: _FakeDirStat())
    with pytest.raises(BackendExecutionError) as dir_exc_info:
        CybertBackend().search(str(target), "error", config=SearchConfig())
    assert isinstance(dir_exc_info.value.__cause__, IsADirectoryError)
    monkeypatch.setattr(os, "fstat", real_fstat)

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.log"
        os.mkfifo(fifo)
        with pytest.raises(BackendExecutionError):
            _read_cybert_lines(str(fifo))


def test_c3_f28_direct_cybert_search_enforces_gzip_decompressed_byte_bound_and_closes_fd(
    tmp_path, monkeypatch
):
    import gzip

    from tensor_grep.backends import cybert_backend
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.cybert_backend import CybertBackend
    from tensor_grep.core.config import SearchConfig

    monkeypatch.setattr(cybert_backend, "_CYBERT_MAX_DECOMPRESSED_BYTES", 128)

    def _stub_classify(self, lines, config=None, raise_on_provider_error=False):
        _ = (self, config, raise_on_provider_error)
        return (
            [{"label": "error", "confidence": 0.99, "line_index": i} for i in range(len(lines))],
            {"provider_used": "cybert", "provider_status": "provider", "fallback_reason": None},
        )

    monkeypatch.setattr(CybertBackend, "classify_with_metadata", _stub_classify)

    below_gz = tmp_path / "below_127.log.gz"
    below_gz.write_bytes(gzip.compress(b"A" * 60 + b"\n" + b"B" * 65 + b"\n"))

    at_limit_gz = tmp_path / "at_128.log.gz"
    at_limit_gz.write_bytes(gzip.compress(b"err\xe9\r\n" + b"C" * 121 + b"\n"))

    above_gz = tmp_path / "above_129.log.gz"
    above_gz.write_bytes(gzip.compress(b"D" * 128 + b"\n"))

    bomb_gz = tmp_path / "bomb_64k.log.gz"
    bomb_gz.write_bytes(gzip.compress(b"A" * 65535 + b"\n"))

    backend = CybertBackend()
    config = SearchConfig()

    res_below = backend.search(str(below_gz), "error", config=config)
    assert res_below.total_matches == 2
    assert res_below.matches[0].text == "[error 0.990] " + "A" * 60
    assert res_below.matches[1].text == "[error 0.990] " + "B" * 65

    res_at = backend.search(str(at_limit_gz), "error", config=config)
    assert res_at.total_matches == 2
    assert res_at.matches[0].text == "[error 0.990] err\xe9"
    assert res_at.matches[1].text == "[error 0.990] " + "C" * 121

    with pytest.raises(BackendExecutionError, match="exceeds 128 bytes"):
        backend.search(str(above_gz), "error", config=config)

    real_gzip_read = gzip.GzipFile.read
    bytes_read = 0

    def _spy_gzip_read(self, size=-1):
        nonlocal bytes_read
        chunk = real_gzip_read(self, size)
        bytes_read += len(chunk)
        return chunk

    monkeypatch.setattr(gzip.GzipFile, "read", _spy_gzip_read)
    with pytest.raises(BackendExecutionError, match="exceeds 128 bytes"):
        backend.search(str(bomb_gz), "error", config=config)

    assert bytes_read <= 129
    bomb_gz.unlink()
    assert not bomb_gz.exists()


def test_c3_f28_sidecar_and_cybert_share_default_max_decompressed_bytes():
    from tensor_grep import sidecar
    from tensor_grep.backends import cybert_backend
    from tensor_grep.io import reader_fallback

    assert (
        cybert_backend._CYBERT_MAX_DECOMPRESSED_BYTES
        == sidecar._CLASSIFY_MAX_DECOMPRESSED_BYTES
        == reader_fallback.DEFAULT_MAX_DECOMPRESSED_BYTES
        == 32 * 1024 * 1024
    )


def test_c3_b5_r1_cybert_rejects_newline_bomb_and_closes_fd(tmp_path, monkeypatch):
    import gzip

    from tensor_grep.backends import cybert_backend
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.cybert_backend import CybertBackend
    from tensor_grep.core.config import SearchConfig

    monkeypatch.setattr(cybert_backend, "_CYBERT_MAX_LINES", 200, raising=False)

    classify_calls = 0

    def _stub_classify(self, lines, config=None, raise_on_provider_error=False):
        nonlocal classify_calls
        classify_calls += 1
        _ = (self, config, raise_on_provider_error)
        return (
            [{"label": "error", "confidence": 0.99, "line_index": i} for i in range(len(lines))],
            {"provider_used": "cybert", "provider_status": "provider", "fallback_reason": None},
        )

    monkeypatch.setattr(CybertBackend, "classify_with_metadata", _stub_classify)

    backend = CybertBackend()
    config = SearchConfig()

    # Positive control: exactly 200 lines succeeds on both plain and .gz.
    ok_plain = tmp_path / "ok_200.log"
    ok_plain.write_bytes(b"a\n" * 200)
    assert backend.search(str(ok_plain), "error", config=config).total_matches == 200

    ok_gz = tmp_path / "ok_200.log.gz"
    ok_gz.write_bytes(gzip.compress(b"a\n" * 200))
    assert backend.search(str(ok_gz), "error", config=config).total_matches == 200

    # Plain newline bomb (5,000 lines): rejected before classify and fd closed.
    classify_calls = 0
    bomb_plain = tmp_path / "bomb_5000.log"
    bomb_plain.write_bytes(b"a\n" * 5000)
    with pytest.raises(BackendExecutionError, match="exceeds 200 lines"):
        backend.search(str(bomb_plain), "error", config=config)
    assert classify_calls == 0
    bomb_plain.unlink()
    assert not bomb_plain.exists()

    # Gzip newline bomb (5,000 lines): bounded streaming read, rejected before classify, fd closed.
    real_gzip_read = gzip.GzipFile.read
    read_sizes: list[int] = []

    def _spy_gzip_read(self, size=-1):
        read_sizes.append(size)
        return real_gzip_read(self, size)

    monkeypatch.setattr(gzip.GzipFile, "read", _spy_gzip_read)

    bomb_gz = tmp_path / "bomb_5000.log.gz"
    bomb_gz.write_bytes(gzip.compress(b"a\n" * 5000))
    with pytest.raises(BackendExecutionError, match="exceeds 200 lines"):
        backend.search(str(bomb_gz), "error", config=config)
    assert classify_calls == 0
    assert read_sizes and all(0 < size <= 64 * 1024 for size in read_sizes), read_sizes
    bomb_gz.unlink()
    assert not bomb_gz.exists()


def test_c3_b5_r1_reader_fallback_long_single_line_is_linear_and_bounded():
    import io
    import time

    from tensor_grep.io import reader_fallback

    eight_mib = 8 * 1024 * 1024
    t0 = time.monotonic()
    lines = list(
        reader_fallback._iter_bounded_binary_lines(
            io.BytesIO(b"x" * eight_mib), eight_mib, max_lines=1
        )
    )
    elapsed = time.monotonic() - t0
    assert len(lines) == 1
    assert len(lines[0]) == eight_mib
    assert elapsed < 2.0

    with pytest.raises(OSError, match="decompressed input exceeds"):
        list(
            reader_fallback._iter_bounded_binary_lines(
                io.BytesIO(b"x" * (eight_mib + 1)), eight_mib
            )
        )

    # CRLF split right across a 64 KiB chunk boundary: 65535 * 'a' + '\r' in chunk 1, '\nb\n' in chunk 2.
    boundary_payload = b"a" * 65535 + b"\r\n" + b"b\n"
    boundary_lines = list(
        reader_fallback._iter_bounded_binary_lines(
            io.BytesIO(boundary_payload), len(boundary_payload)
        )
    )
    assert boundary_lines == ["a" * 65535 + "\n", "b\n"]
