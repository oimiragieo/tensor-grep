"""Contract tests for compiled Rust native embeddings and Python/Rust graceful fallback."""

from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from typer.testing import CliRunner

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli import doctor_payload, version_info
from tensor_grep.cli.main import app
from tensor_grep.core import retrieval_dense
from tensor_grep.core.retrieval_chunker import Chunk


def test_native_embeddings_ready_reflects_compiled_extension_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    assert version_info.native_embeddings_ready() is False
    assert retrieval_dense.native_embeddings_ready() is False

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda _name: SimpleNamespace(native_embeddings_ready=lambda: False),
    )
    assert version_info.native_embeddings_ready() is False
    assert retrieval_dense.native_embeddings_ready() is False

    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda _name: SimpleNamespace(native_embeddings_ready=lambda: True),
    )
    assert version_info.native_embeddings_ready() is True
    assert retrieval_dense.native_embeddings_ready() is True
    assert "Native Embeddings: ready" in version_info.version_detail_lines()


def test_dense_routing_status_reports_explicit_backend_and_fallback_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retrieval_dense, "native_embeddings_ready", lambda: True)
    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (True, None))
    priority_status = retrieval_dense.dense_routing_status()
    assert priority_status == {
        "native_embeddings_ready": True,
        "model2vec_available": True,
        "routing_backend": "Model2VecDense",
        "embedding_kind": "model2vec_static_weights",
        "trained_weights": True,
        "fallback_reason": None,
    }

    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (False, "model2vec missing"))
    native_status = retrieval_dense.dense_routing_status()
    assert native_status["native_embeddings_ready"] is True
    assert native_status["model2vec_available"] is False
    assert native_status["routing_backend"] == "RustNativeEmbeddings"
    assert native_status["embedding_kind"] == "hashed_token_vectors"
    assert native_status["trained_weights"] is False
    assert "model2vec missing" in str(native_status["fallback_reason"])
    assert "hashed-token vectors" in str(native_status["fallback_reason"])

    monkeypatch.setattr(retrieval_dense, "native_embeddings_ready", lambda: False)
    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (True, None))
    py_status = retrieval_dense.dense_routing_status()
    assert py_status["native_embeddings_ready"] is False
    assert py_status["model2vec_available"] is True
    assert py_status["routing_backend"] == "Model2VecDense"
    assert py_status["embedding_kind"] == "model2vec_static_weights"
    assert py_status["trained_weights"] is True
    assert py_status["fallback_reason"] is None

    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (False, "model2vec missing"))
    bm25_status = retrieval_dense.dense_routing_status()
    assert bm25_status["native_embeddings_ready"] is False
    assert bm25_status["model2vec_available"] is False
    assert bm25_status["routing_backend"] == "Bm25Fallback"
    assert bm25_status["embedding_kind"] is None
    assert bm25_status["trained_weights"] is False
    assert "model2vec missing" in str(bm25_status["fallback_reason"])


def test_load_preferred_dense_model_uses_native_when_ready_and_falls_back_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fake_embed(texts: list[str], dim: int) -> list[list[float]]:
        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * dim
            if "auth" in text.lower() or "login" in text.lower():
                vec[0] = 1.0
            else:
                vec[1] = 1.0
            out.append(vec)
        return out

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda _name: SimpleNamespace(
            native_embeddings_ready=lambda: True,
            native_embed_texts=_fake_embed,
        ),
    )

    # External model2vec retains priority whenever dense_available() is True and model loads.
    sentinel = object()
    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (True, None))
    monkeypatch.setattr(retrieval_dense, "load_dense_model", lambda _path: sentinel)
    preferred_model, preferred_meta = retrieval_dense.load_preferred_dense_model(tmp_path)
    assert preferred_model is sentinel
    assert preferred_meta["routing_backend"] == "Model2VecDense"
    assert preferred_meta["trained_weights"] is True
    assert preferred_meta["fallback_reason"] is None

    # When model2vec is installed but not fetched, fall back to honest Rust hashed-token vectors.
    monkeypatch.setattr(
        retrieval_dense,
        "load_dense_model",
        lambda _path: (_ for _ in ()).throw(
            retrieval_dense.DenseUnavailableError("model not fetched")
        ),
    )
    not_fetched_model, not_fetched_meta = retrieval_dense.load_preferred_dense_model(
        tmp_path, dim=8
    )
    assert isinstance(not_fetched_model, retrieval_dense.NativeEmbeddingsModel)
    assert not_fetched_meta["routing_backend"] == "RustNativeEmbeddings"
    assert not_fetched_meta["embedding_kind"] == "hashed_token_vectors"
    assert not_fetched_meta["trained_weights"] is False
    assert "not fetched" in str(not_fetched_meta["fallback_reason"])

    # When model2vec is missing and native embeddings are ready, use NativeEmbeddingsModel honestly.
    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (False, "model2vec missing"))
    model, meta = retrieval_dense.load_preferred_dense_model(dim=8)
    assert isinstance(model, retrieval_dense.NativeEmbeddingsModel)
    assert meta["native_embeddings_ready"] is True
    assert meta["routing_backend"] == "RustNativeEmbeddings"
    assert meta["embedding_kind"] == "hashed_token_vectors"
    assert meta["trained_weights"] is False
    assert "hashed-token vectors" in str(meta["fallback_reason"])

    chunks = [
        Chunk(file_path="auth.py", start_line=1, end_line=2, text="def login_user(): pass"),
        Chunk(file_path="db.py", start_line=1, end_line=2, text="def close_pool(): pass"),
    ]
    index = retrieval_dense.DenseIndex(chunks, model)
    assert index.dim == 8
    ranked = index.query("verify auth")
    assert ranked[0][0] == 0

    # When native embeddings are not compiled and model2vec is missing, fail visibly as recoverable.
    monkeypatch.setattr(retrieval_dense, "native_embeddings_ready", lambda: False)
    with pytest.raises(retrieval_dense.DenseUnavailableError, match="native-embeddings"):
        retrieval_dense.load_preferred_dense_model(tmp_path)

    # When native embeddings are not compiled but model2vec is available, fall back to load_dense_model.
    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (True, None))
    monkeypatch.setattr(retrieval_dense, "load_dense_model", lambda _path: sentinel)
    fallback_model, fallback_meta = retrieval_dense.load_preferred_dense_model(tmp_path)
    assert fallback_model is sentinel
    assert fallback_meta["native_embeddings_ready"] is False
    assert fallback_meta["routing_backend"] == "Model2VecDense"
    assert fallback_meta["trained_weights"] is True
    assert fallback_meta["fallback_reason"] is None


def test_native_embeddings_model_fails_closed_on_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retrieval_dense, "native_embeddings_ready", lambda: True)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda _name: SimpleNamespace(
            native_embed_texts=lambda _texts, _dim: (_ for _ in ()).throw(
                RuntimeError("corrupt native runtime")
            )
        ),
    )

    model = retrieval_dense.NativeEmbeddingsModel(dim=16)
    with pytest.raises(BackendExecutionError, match="corrupt native runtime"):
        model.encode(["hello"])


def test_native_embeddings_uncompiled_runtime_degrades_or_raises_predictably() -> None:
    try:
        rust_core = importlib.import_module("tensor_grep.rust_core")
    except ImportError:
        pytest.skip("compiled rust_core extension not present in this environment")

    ready = bool(rust_core.native_embeddings_ready())
    assert isinstance(ready, bool)
    if ready:
        vecs = rust_core.native_embed_texts(["def parse_ast(): pass", "cuda kernel"], 64)
        assert len(vecs) == 2
        assert len(vecs[0]) == 64
        arr = np.asarray(vecs, dtype=np.float32)
        assert np.all(np.isfinite(arr))
    elif hasattr(rust_core, "native_embed_texts"):
        with pytest.raises(RuntimeError, match="native-embeddings"):
            rust_core.native_embed_texts(["hello"], 64)


def test_doctor_payload_surfaces_native_embeddings_ready_boolean(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor_payload, "_native_embeddings_ready", lambda: True)
    payload = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert payload["native_embeddings_ready"] is True
    assert "dense_routing" in payload
    assert "trained_weights" in payload["dense_routing"]

    monkeypatch.setattr(doctor_payload, "_native_embeddings_ready", lambda: False)
    payload_off = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert payload_off["native_embeddings_ready"] is False


def test_native_embeddings_python_bounds_shape_and_finite_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_dim in (0, -4, 4097, True):
        with pytest.raises(ValueError, match="embedding dimension"):
            retrieval_dense.NativeEmbeddingsModel(dim=bad_dim)

    model = retrieval_dense.NativeEmbeddingsModel(dim=4)
    with pytest.raises(ValueError, match="texts count"):
        model.encode([])
    with pytest.raises(ValueError, match="texts count"):
        model.encode(["a"] * 4097)
    with pytest.raises(ValueError, match="byte length"):
        model.encode(["x" * 65537])
    with pytest.raises(ValueError, match="aggregate text byte length"):
        model.encode(["x" * 32_768] * 513)

    wide_model = retrieval_dense.NativeEmbeddingsModel(dim=2048)
    with pytest.raises(ValueError, match="output element count"):
        wide_model.encode(["a"] * 2049)

    monkeypatch.setattr(retrieval_dense, "native_embeddings_ready", lambda: True)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda _name: SimpleNamespace(native_embed_texts=lambda _texts, _dim: [[1.0, 2.0]]),
    )
    with pytest.raises(BackendExecutionError, match="shape mismatch"):
        model.encode(["hello"])

    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda _name: SimpleNamespace(
            native_embed_texts=lambda _texts, _dim: [[1.0, float("nan"), 0.0, 0.0]]
        ),
    )
    with pytest.raises(BackendExecutionError, match="non-finite"):
        model.encode(["hello"])

    class _NanModel:
        def encode(self, texts: list[str]) -> np.ndarray:
            return np.full((len(texts), 4), float("inf"), dtype=np.float32)

    with pytest.raises(BackendExecutionError, match="non-finite"):
        retrieval_dense._encode_matrix(_NanModel(), ["hello"])


def test_native_embeddings_rust_bounds_and_cosine_edge_cases() -> None:
    try:
        rust_core = importlib.import_module("tensor_grep.rust_core")
    except ImportError:
        pytest.skip("compiled rust_core extension not present in this environment")

    if not bool(rust_core.native_embeddings_ready()):
        pytest.skip("native-embeddings feature is not compiled in rust_core")

    with pytest.raises(ValueError):
        rust_core.native_embed_texts([], 8)
    with pytest.raises(ValueError):
        rust_core.native_embed_texts(["a"], 0)
    with pytest.raises(ValueError):
        rust_core.native_embed_texts(["a"], 4097)
    with pytest.raises(ValueError):
        rust_core.native_embed_texts(["a"] * 4097, 1)
    with pytest.raises(ValueError):
        rust_core.native_embed_texts(["x" * 65537], 8)
    with pytest.raises(ValueError):
        rust_core.native_embed_texts(["a"] * 2049, 2048)

    with pytest.raises(ValueError):
        rust_core.native_embed_cosine_similarity([], [])
    with pytest.raises(ValueError):
        rust_core.native_embed_cosine_similarity([1.0], [1.0, 2.0])
    with pytest.raises(ValueError):
        rust_core.native_embed_cosine_similarity([1.0] * 4097, [1.0] * 4097)
    with pytest.raises(ValueError):
        rust_core.native_embed_cosine_similarity([float("nan"), 1.0], [1.0, 1.0])
    with pytest.raises(ValueError):
        rust_core.native_embed_cosine_similarity([1.0, 1.0], [float("inf"), 1.0])

    assert rust_core.native_embed_cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)


def test_tg_find_and_doctor_surface_dense_routing_fallback_honestly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fake_embed(texts: list[str], dim: int) -> list[list[float]]:
        return [[1.0 if "invoice" in t.lower() else 0.1] + [0.0] * (dim - 1) for t in texts]

    (tmp_path / "billing.py").write_text(
        "def compute_invoice_total(items):\n    return sum(items)\n", encoding="utf-8"
    )
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda _name: SimpleNamespace(
            native_embeddings_ready=lambda: True,
            native_embed_texts=_fake_embed,
        ),
    )
    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (False, "model2vec missing"))

    find_res = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])
    assert find_res.exit_code == 0, find_res.output
    find_payload = json.loads(find_res.stdout)
    assert find_payload["routing_backend"] == "HybridFindBackend"
    assert find_payload["install_state"] == "dense_ready"
    assert "hashed-token vectors" in str(find_payload.get("rank_fallback_reason"))
    assert "trained_weights=False" in str(find_payload.get("rank_fallback_reason"))

    doc_res = CliRunner().invoke(app, ["doctor", str(tmp_path), "--fast", "--json", "--no-lsp"])
    assert doc_res.exit_code == 0, doc_res.output
    doc_payload = json.loads(doc_res.stdout)
    assert doc_payload["dense_routing"]["routing_backend"] == "RustNativeEmbeddings"
    assert doc_payload["dense_routing"]["embedding_kind"] == "hashed_token_vectors"
    assert doc_payload["dense_routing"]["trained_weights"] is False

    # When external model2vec is available and loads, it retains priority over native fallback.
    class _ExternalModel:
        def encode(self, texts: list[str]) -> np.ndarray:
            return np.ones((len(texts), 4), dtype=np.float32)

    monkeypatch.setattr(retrieval_dense, "dense_available", lambda: (True, None))
    monkeypatch.setattr(retrieval_dense, "load_dense_model", lambda _p: _ExternalModel())
    ext_res = CliRunner().invoke(app, ["find", "invoice", str(tmp_path), "--json"])
    assert ext_res.exit_code == 0, ext_res.output
    ext_payload = json.loads(ext_res.stdout)
    assert ext_payload.get("rank_fallback_reason") is None
