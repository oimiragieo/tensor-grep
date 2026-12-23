"""CPU dense-embedding leg for local hybrid semantic search (`tg search --semantic`, roadmap #27).

Uses `model2vec <https://github.com/MinishLab/model2vec>`_ (MIT) -- a pure-numpy static-embedding
runtime with NO torch/GPU dependency -- paired with the MIT-licensed
`minishlab/potion-code-16M <https://huggingface.co/minishlab/potion-code-16M>`_ model (256-dim,
code-distilled, ~64MB F32). The model is fetched ONCE to a local directory; every search after
that is fully offline.

Fail-closed contract (see AGENTS.md "Backend Fail-Closed Contract"):

- extra not installed, or the model directory has not been fetched -> :class:`DenseUnavailableError`
  (a RECOVERABLE condition; callers MUST catch it and degrade visibly to BM25-only -- stderr +
  ``SearchResult.rank_fallback_reason`` -- never silently, never mislabeled "semantic").
- the model directory exists but fails to load, or produces a malformed embedding shape at
  encode time -> :class:`~tensor_grep.backends.base.BackendExecutionError` (unrecoverable; the
  caller must fail loudly instead of returning a clean-empty result), EXCEPT the specific
  dim-mismatch shape check in :meth:`DenseIndex.query`, which is intentionally recoverable (see
  its docstring) so a broken encoder degrades visibly instead of crashing deep inside a numpy
  matrix multiply.

This module also owns a checksum-pinned fetch of the potion-code-16M model files themselves --
:func:`fetch_dense_model` (importable) and ``python -m tensor_grep.core.retrieval_dense --fetch``
(CLI), mirroring :func:`~tensor_grep.core.retrieval_late.fetch_late_model`'s precedent exactly: a
pinned HF commit SHA (never ``main``), a per-file SHA-256 + exact-byte-size manifest, a
byte-capped + time-bound + wall-clock-deadline-bounded download, atomic verify-before-install, and
fail-closed refuse + cleanup on any mismatch -- never a partial install. Never auto-downloads at
query time; fetch is an explicit user action only.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import math
import os
import shutil
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.core.retrieval_chunker import Chunk

if TYPE_CHECKING:
    import numpy as np

_DEFAULT_MODEL_SUBDIR = ("models", "potion-code-16M")


class DenseUnavailableError(RuntimeError):
    """The dense leg cannot run for a RECOVERABLE reason.

    Covers: the model has not been fetched to disk, or a defensive shape check caught a
    malformed/mismatched embedding. Callers MUST catch this and degrade to BM25-only (stderr +
    ``rank_fallback_reason``) rather than let it propagate as a crash or return an empty result
    silently. Distinct from :class:`~tensor_grep.backends.base.BackendExecutionError`, which is
    for a genuine backend fault the caller cannot recover from in-process (e.g. a corrupt model
    directory the loader cannot parse at all).
    """


def native_embeddings_ready() -> bool:
    """Return True only when ``tensor_grep.rust_core`` is compiled with ``native-embeddings``."""
    try:
        if importlib.util.find_spec("tensor_grep.rust_core") is None:
            return False
        rust_core = importlib.import_module("tensor_grep.rust_core")
        probe = getattr(rust_core, "native_embeddings_ready", None)
        return bool(callable(probe) and probe())
    except (ImportError, ModuleNotFoundError, OSError, AttributeError, RuntimeError, ValueError):
        return False


def dense_available() -> tuple[bool, str | None]:
    """Lazy-import probe: can the dense leg even attempt to run in this environment?

    Returns ``(True, None)`` when both ``model2vec`` and ``numpy`` import cleanly, else
    ``(False, human_reason)``. This is a pure import check -- it does NOT check whether the model
    has been fetched to disk; see :func:`load_dense_model` for that.
    """
    if "model2vec" in sys.modules:
        if sys.modules["model2vec"] is None:
            return False, (
                "BM25 lexical ranking active (100% functional). For dense semantic vector reranking, "
                "run `tg install-dense` (or pip install 'tensor-grep[semantic]'): "
                "model2vec not installed (import of model2vec halted; None in sys.modules)"
            )
    elif importlib.util.find_spec("model2vec") is None:
        return False, (
            "BM25 lexical ranking active (100% functional). For dense semantic vector reranking, "
            "run `tg install-dense` (or pip install 'tensor-grep[semantic]'): "
            "model2vec not installed (No module named 'model2vec')"
        )
    if "numpy" in sys.modules:
        if sys.modules["numpy"] is None:
            return (
                False,
                "semantic ranking unavailable: numpy not installed "
                "(import of numpy halted; None in sys.modules)",
            )
    elif importlib.util.find_spec("numpy") is None:
        return False, "semantic ranking unavailable: numpy not installed (No module named 'numpy')"
    return True, None


_MAX_NATIVE_EMBED_DIM = 4096
_MAX_NATIVE_EMBED_TEXTS = 4096
_MAX_NATIVE_EMBED_TEXT_BYTES = 65_536
_MAX_NATIVE_EMBED_OUTPUT_FLOATS = 4_194_304


def _validate_native_embed_dim(dim: int) -> int:
    if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1 or dim > _MAX_NATIVE_EMBED_DIM:
        raise ValueError(
            f"embedding dimension must be an integer in 1..={_MAX_NATIVE_EMBED_DIM}, got {dim!r}"
        )
    return dim


def dense_routing_status() -> dict[str, Any]:
    """Return explicit, fail-closed dense embedding routing metadata."""
    native_ready = native_embeddings_ready()
    model2vec_ok, model2vec_reason = dense_available()
    if model2vec_ok:
        return {
            "native_embeddings_ready": native_ready,
            "model2vec_available": True,
            "routing_backend": "Model2VecDense",
            "embedding_kind": "model2vec_static_weights",
            "trained_weights": True,
            "fallback_reason": None,
        }
    if native_ready:
        return {
            "native_embeddings_ready": True,
            "model2vec_available": False,
            "routing_backend": "RustNativeEmbeddings",
            "embedding_kind": "hashed_token_vectors",
            "trained_weights": False,
            "fallback_reason": (
                f"{model2vec_reason}; using Rust hashed-token vectors "
                "(embedding_kind=hashed_token_vectors, trained_weights=False)"
            ),
        }
    return {
        "native_embeddings_ready": False,
        "model2vec_available": False,
        "routing_backend": "Bm25Fallback",
        "embedding_kind": None,
        "trained_weights": False,
        "fallback_reason": (
            f"native-embeddings Rust feature is not compiled in rust_core; {model2vec_reason}"
        ),
    }


class NativeEmbeddingsModel:
    """Duck-typed static embedding encoder backed by compiled ``rust_core`` native embeddings."""

    def __init__(self, *, dim: int = 256) -> None:
        self.dim = _validate_native_embed_dim(dim)

    def encode(self, texts: list[str]) -> np.ndarray:
        import numpy as np

        dim = _validate_native_embed_dim(self.dim)
        text_list = list(texts)
        if not text_list or len(text_list) > _MAX_NATIVE_EMBED_TEXTS:
            raise ValueError(
                f"texts count {len(text_list)} must be within 1..={_MAX_NATIVE_EMBED_TEXTS}"
            )
        if len(text_list) * dim > _MAX_NATIVE_EMBED_OUTPUT_FLOATS:
            raise ValueError(
                f"embedding output element count {len(text_list) * dim} exceeds maximum "
                f"{_MAX_NATIVE_EMBED_OUTPUT_FLOATS}"
            )
        total_bytes = 0
        max_total_bytes = 16 * 1024 * 1024
        for idx, text in enumerate(text_list):
            if len(text) > _MAX_NATIVE_EMBED_TEXT_BYTES:
                raise ValueError(
                    f"texts[{idx}] UTF-8 byte length exceeds maximum {_MAX_NATIVE_EMBED_TEXT_BYTES}"
                )
            encoded_len = len(text.encode("utf-8"))
            if encoded_len > _MAX_NATIVE_EMBED_TEXT_BYTES:
                raise ValueError(
                    f"texts[{idx}] UTF-8 byte length exceeds maximum {_MAX_NATIVE_EMBED_TEXT_BYTES}"
                )
            total_bytes += encoded_len
            if total_bytes > max_total_bytes:
                raise ValueError(
                    f"aggregate text byte length {total_bytes} exceeds maximum {max_total_bytes}"
                )

        if not native_embeddings_ready():
            raise DenseUnavailableError(
                "native-embeddings feature is not compiled in rust_core; "
                "rebuild with `--features native-embeddings` or use Python model2vec"
            )
        try:
            rust_core = importlib.import_module("tensor_grep.rust_core")
            embed_fn = getattr(rust_core, "native_embed_texts", None)
            if not callable(embed_fn):
                raise DenseUnavailableError(
                    "tensor_grep.rust_core is missing native_embed_texts symbol"
                )
            vectors = embed_fn(text_list, dim)
            if not text_list:
                arr = np.asarray(vectors, dtype=np.float32)
                if arr.size == 0 and arr.shape in ((0,), (0, dim)):
                    return np.zeros((0, dim), dtype=np.float32)
            else:
                arr = np.asarray(vectors, dtype=np.float32)
        except DenseUnavailableError:
            raise
        except Exception as exc:
            raise BackendExecutionError(f"native Rust embedding encode failed: {exc}") from exc

        if arr.shape != (len(text_list), dim):
            raise BackendExecutionError(
                f"native Rust embedding shape mismatch: expected {(len(text_list), dim)}, "
                f"got {arr.shape}"
            )
        if not bool(np.all(np.isfinite(arr))):
            raise BackendExecutionError("native Rust embedding output contains non-finite values")
        return arr


def load_preferred_dense_model(
    model_dir: str | Path | None = None,
    *,
    dim: int = 256,
) -> tuple[Any, dict[str, Any]]:
    """Load external model2vec when available, else Rust hashed-token fallback or fail visibly."""
    status = dense_routing_status()
    if status["model2vec_available"]:
        resolved_dir = Path(model_dir) if model_dir is not None else default_model_dir()
        try:
            return load_dense_model(resolved_dir), status
        except DenseUnavailableError as exc:
            if status["native_embeddings_ready"]:
                fallback_meta = {
                    "native_embeddings_ready": True,
                    "model2vec_available": True,
                    "routing_backend": "RustNativeEmbeddings",
                    "embedding_kind": "hashed_token_vectors",
                    "trained_weights": False,
                    "fallback_reason": (
                        f"{exc}; using Rust hashed-token vectors "
                        "(embedding_kind=hashed_token_vectors, trained_weights=False)"
                    ),
                }
                return NativeEmbeddingsModel(dim=dim), fallback_meta
            raise
    if status["native_embeddings_ready"]:
        return NativeEmbeddingsModel(dim=dim), status
    raise DenseUnavailableError(str(status["fallback_reason"]))


def default_model_dir() -> Path:
    """Resolve the fetched dense-model directory.

    ``TG_SEMANTIC_MODEL_DIR`` if set, else ``~/.tensor-grep/models/potion-code-16M`` -- the
    single per-machine cache so the model is downloaded once and every repo/search reuses it.
    """
    env = os.environ.get("TG_SEMANTIC_MODEL_DIR")
    if env:
        return Path(env)
    return Path.home() / ".tensor-grep" / Path(*_DEFAULT_MODEL_SUBDIR)


def load_dense_model(model_dir: str | Path) -> Any:
    """Load the model2vec ``StaticModel`` from ``model_dir``.

    Raises :class:`DenseUnavailableError` (recoverable) when the directory does not exist --
    "model not fetched" is an expected, visibly-degraded state, not a crash. Raises
    :class:`BackendExecutionError` (unrecoverable) when the directory exists but the model fails
    to load (corrupt or incompatible files) -- that is a genuine backend fault, never a silent
    clean-empty result.
    """
    path = Path(model_dir)
    if not path.is_dir():
        raise DenseUnavailableError(
            "semantic ranking unavailable: model not fetched -- expected a model2vec "
            f"StaticModel directory at {path}; run "
            "`python -m tensor_grep.core.retrieval_dense --fetch` (or set TG_SEMANTIC_MODEL_DIR) "
            "to provide one"
        )
    try:
        from model2vec import StaticModel

        return StaticModel.from_pretrained(str(path))
    except Exception as exc:  # any load failure here is a genuine backend fault
        raise BackendExecutionError(
            f"dense model at {path} failed to load (corrupt or incompatible): {exc}"
        ) from exc


def _encode_matrix(model: Any, texts: list[str]) -> np.ndarray:
    """Encode ``texts`` raw (no BM25 tokenization -- static embeddings tokenize internally) and
    shape-validate the result into a 2-D ``float32`` matrix.

    ``model.encode`` and ``np.asarray`` are third-party/numpy calls outside this module's control:
    a broken or incompatible model can raise anything (a bare ``RuntimeError`` from model2vec, a
    ``ValueError`` from numpy refusing to build an array out of a ragged nested sequence, etc). Per
    the Backend Fail-Closed Contract (module docstring), that is a genuine unrecoverable backend
    fault, not the deliberately-recoverable shape mismatch below -- so it is re-raised as
    :class:`~tensor_grep.backends.base.BackendExecutionError`, never left to propagate raw.
    """
    import numpy as np

    try:
        raw = model.encode(texts)
        matrix = np.asarray(raw, dtype=np.float32)
    except Exception as exc:
        raise BackendExecutionError(
            f"dense model encode failed for {len(texts)} input(s): {exc}"
        ) from exc
    if not texts and matrix.size == 0:
        return np.zeros((0, 0), dtype=np.float32)
    if matrix.ndim == 1:
        # Some encoders collapse a single-text batch to a 1-D vector; treat it as one row.
        matrix = matrix.reshape(1, -1)
    if matrix.ndim != 2 or matrix.shape[0] != len(texts):
        raise DenseUnavailableError(
            "semantic ranking unavailable: dense model produced a malformed embedding shape "
            f"{matrix.shape} for {len(texts)} input(s)"
        )
    if matrix.shape[1] < 1 or matrix.shape[1] > _MAX_NATIVE_EMBED_DIM:
        raise BackendExecutionError(
            f"dense model produced invalid embedding dimension {matrix.shape[1]} "
            f"(expected 1..={_MAX_NATIVE_EMBED_DIM})"
        )
    if not bool(np.all(np.isfinite(matrix))):
        raise BackendExecutionError(
            f"dense model produced non-finite embeddings for {len(texts)} input(s)"
        )
    return matrix


def _l2_normalize(matrix: np.ndarray) -> np.ndarray:
    import numpy as np

    work = np.asarray(matrix, dtype=np.float64)
    if work.size == 0:
        return work.astype(np.float32, copy=False)
    max_abs = np.max(np.abs(work), axis=1, keepdims=True)
    safe_max = np.where(max_abs == 0.0, 1.0, max_abs)
    scaled = work / safe_max
    norms = np.linalg.norm(scaled, axis=1, keepdims=True)
    norms[norms == 0.0] = 1.0
    return (scaled / norms).astype(np.float32, copy=False)


class DenseStageTimings:
    """Wall-clock seconds for each phase of one dense-retrieval operation.

    P12 (docs/plans/2026-09-07-agentic-quality-simplification.md Task 12): the prior P12 proposal
    ("cut latency from ~80ms to <10ms via ONNX+AVX-512") had no per-phase measurement backing it --
    this is the measurement instrument that must exist BEFORE any such optimization is chosen.
    Fields are ``float | None``: ``None`` means that phase did not run for this call (e.g.
    ``corpus_encode_s`` is only set on :class:`DenseIndex` construction, never on ``query()``).
    """

    __slots__ = ("corpus_encode_s", "query_encode_s", "score_s", "sort_s")

    def __init__(
        self,
        *,
        corpus_encode_s: float | None = None,
        query_encode_s: float | None = None,
        score_s: float | None = None,
        sort_s: float | None = None,
    ) -> None:
        self.corpus_encode_s = corpus_encode_s
        self.query_encode_s = query_encode_s
        self.score_s = score_s
        self.sort_s = sort_s

    def as_dict(self) -> dict[str, float | None]:
        return {
            "corpus_encode_s": self.corpus_encode_s,
            "query_encode_s": self.query_encode_s,
            "score_s": self.score_s,
            "sort_s": self.sort_s,
        }

    def __repr__(self) -> str:  # pragma: no cover - debug convenience only
        return f"DenseStageTimings({self.as_dict()!r})"


class DenseIndex:
    """In-memory dense (cosine) index over a chunk corpus.

    Vectors are L2-normalized so a plain dot product IS cosine similarity. Chunk text is fed to
    the model RAW -- static embeddings tokenize internally, so this deliberately does NOT reuse
    ``retrieval_lexical.split_terms`` (that tokenizer stays the BM25 leg's alone).
    """

    def __init__(self, chunks: list[Chunk], model: Any) -> None:
        import numpy as np

        self.chunks = list(chunks)
        self.model = model
        # P12 (Task 12 checkbox 2): corpus-encode is timed unconditionally -- it is cheap
        # (one perf_counter pair) and construction-time-only, so there is no reason to gate it
        # behind an opt-in flag the way a hot per-query path would need.
        self.corpus_encode_s: float = 0.0
        if not self.chunks:
            self._matrix: np.ndarray = np.zeros((0, 0), dtype=np.float32)
            return

        _start = time.perf_counter()
        vectors = _encode_matrix(model, [c.text for c in self.chunks])
        self.corpus_encode_s = time.perf_counter() - _start
        self._matrix = _l2_normalize(vectors)

    @property
    def dim(self) -> int:
        return int(self._matrix.shape[1]) if self._matrix.size else 0

    def query(self, text: str, *, top_k: int = 10) -> list[tuple[int, float]]:
        """Rank chunks by cosine similarity to ``text``; returns ``(chunk_index, score)`` desc.

        Ties break by ascending chunk index (mirrors ``Bm25Index.query``), so results are fully
        deterministic. Raises :class:`DenseUnavailableError` -- NOT a raw ``IndexError``/
        ``ValueError`` -- if the query embedding's dimensionality does not match the index's: a
        defensive shape check so a broken/inconsistent model degrades visibly (BM25-only) instead
        of crashing deep inside a numpy matrix multiply.
        """
        ranked, _timings = self.query_with_timings(text, top_k=top_k)
        return ranked

    def query_with_timings(
        self, text: str, *, top_k: int = 10
    ) -> tuple[list[tuple[int, float]], DenseStageTimings]:
        """Identical ranking to :meth:`query`, plus separately-measured query_encode/score/sort
        phase timings (P12, Task 12 checkbox 2). Never changes ranking or tie-break order --
        the returned list is byte-for-byte the same object shape as ``query()`` would return.
        """
        if top_k <= 0 or not self.chunks or self._matrix.size == 0:
            return [], DenseStageTimings()

        _encode_start = time.perf_counter()
        query_matrix = _encode_matrix(self.model, [text])
        query_encode_s = time.perf_counter() - _encode_start
        if query_matrix.shape[1] != self._matrix.shape[1]:
            raise DenseUnavailableError(
                "semantic ranking unavailable: query embedding dim "
                f"{query_matrix.shape[1]} does not match index dim {self._matrix.shape[1]} "
                "(dim mismatch)"
            )
        query_vec = _l2_normalize(query_matrix)[0]

        _score_start = time.perf_counter()
        scores = self._matrix @ query_vec
        score_s = time.perf_counter() - _score_start

        _sort_start = time.perf_counter()
        ranked = sorted(enumerate(scores.tolist()), key=lambda item: (-item[1], item[0]))
        ranked = ranked[:top_k]
        sort_s = time.perf_counter() - _sort_start

        timings = DenseStageTimings(
            corpus_encode_s=self.corpus_encode_s,
            query_encode_s=query_encode_s,
            score_s=score_s,
            sort_s=sort_s,
        )
        return ranked, timings


# ---------------------------------------------------------------------------------------------
# Checksum-pinned fetch of the potion-code-16M model files (mirrors
# ``retrieval_late.py``'s LateOn-Code-edge fetch -- see that module for the full design
# rationale). Never auto-downloads at query time; fetch is an explicit user action only, via
# ``python -m tensor_grep.core.retrieval_dense --fetch``.
# ---------------------------------------------------------------------------------------------

# `minishlab/potion-code-16M` (MIT; see NOTICE). Pinned to a fixed commit SHA via a
# `resolve/<sha>/...` URL (never `/resolve/main/...`) so the fetched content is immutable
# regardless of future upstream changes. Resolved 2026-07-16 via `git ls-remote
# https://huggingface.co/minishlab/potion-code-16M` (the repo's `refs/heads/main` at fetch time).
_HF_REPO = "minishlab/potion-code-16M"
_HF_REVISION = "1b0ff71095656b23306542bbad34a09109673720"
_HF_RESOLVE_BASE = f"https://huggingface.co/{_HF_REPO}/resolve/{_HF_REVISION}"

# filename -> (sha256_hex, exact_byte_size). This is exactly the 3-file model2vec "native" layout
# `StaticModel.from_pretrained` requires (model2vec's `persistence/datamodels.py`
# `FOLDER_LAYOUTS[0]`: `config.json` + `model.safetensors` + `tokenizer.json`, verified against
# the model2vec source). The upstream repo ALSO carries `modules.json` and `README.md`, but
# neither is read by the loader (`persistence/persistence.py::load_pretrained`), so both are
# deliberately excluded from the pinned manifest -- fewer pinned files means less to verify and
# less that can silently drift.
#
# Computed by downloading each file from the pinned revision above and hashing locally, verified
# 2026-07-16 via THREE independent tools (Python `hashlib.sha256`, PowerShell `Get-FileHash`, and
# `certutil -hashfile`, all byte-identical) -- see supply-chain-hardening skill H6
# "SHA-confirmation discipline": never trust an agent-reported or sidecar SHA, always
# download+hash to confirm. `model.safetensors`' hash additionally cross-checks the HF API tree
# endpoint's LFS pointer `oid` (sha256) for the pinned revision, obtained WITHOUT downloading the
# file first (`GET /api/models/minishlab/potion-code-16M/tree/<revision>`) -- all four independent
# sources agree.
_FETCH_MANIFEST: dict[str, tuple[str, int]] = {
    "model.safetensors": (
        "ca6159081a6e96cebe4ad878e5e8437bfccc761e8db16223370149cd2faa6c0b",
        64_299_272,
    ),
    "tokenizer.json": (
        "8e84217af15e70e8127c855435fc3d8a4cd91d7bbe686f72e75f188118ec78ae",
        1_041_917,
    ),
    "config.json": (
        "edf07552b5d768d556ded176d19f3a34f25360548de3a246d226ce8e28647914",
        97,
    ),
}

_MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024  # per-file cap; the largest pinned file is ~64.3 MB
_DOWNLOAD_TIMEOUT_S = 60.0
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024


def _download_bounded(url: str, *, max_bytes: int, timeout_s: float) -> bytes:
    """Stream ``url`` fully into memory, refusing to exceed ``max_bytes``
    (supply-chain-hardening H2: byte-capped + time-bound). The cap is enforced per-chunk during
    the read, not after buffering the whole body, so an oversized response cannot exhaust memory
    before the cap trips.

    ALSO enforces a total wall-clock deadline across the whole streamed read
    (``TG_SEMANTIC_FETCH_DEADLINE_S``, default 300s -- generous for a ~65MB download on a slow
    link). ``timeout_s`` only bounds a SINGLE ``resp.read()`` call, so a malicious/compromised
    server that keeps every individual recv just under ``timeout_s`` (and every chunk under
    ``max_bytes``) -- a slow-drip -- could otherwise hang the fetch indefinitely. This is an
    ADDITIVE third bound: it does not change the per-recv socket timeout or the byte cap. Mirrors
    ``retrieval_late._download_bounded`` exactly (see that module for the original design note,
    review security-gate nit #87).

    Raises a plain ``OSError``/``ValueError`` on any failure (network error, timeout, the byte
    cap, or the wall-clock deadline). The caller (:func:`fetch_dense_model`) wraps ALL of this
    uniformly into :class:`~tensor_grep.backends.base.BackendExecutionError`.
    """
    raw_deadline = os.environ.get("TG_SEMANTIC_FETCH_DEADLINE_S", "300")
    try:
        deadline_s = float(raw_deadline)
    except (TypeError, ValueError):
        deadline_s = 300.0
    if not (math.isfinite(deadline_s) and deadline_s > 0):
        deadline_s = 300.0
    start = time.monotonic()
    request = urllib.request.Request(url, headers={"User-Agent": "tensor-grep-semantic-fetch"})
    with urllib.request.urlopen(request, timeout=timeout_s) as resp:
        buffer = bytearray()
        while True:
            chunk = resp.read(_DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            buffer.extend(chunk)
            if len(buffer) > max_bytes:
                raise ValueError(f"{url} exceeded the {max_bytes}-byte cap")
            if time.monotonic() - start > deadline_s:
                raise ValueError(f"{url} exceeded the {deadline_s}s total download deadline")
        return bytes(buffer)


def fetch_dense_model(dest_dir: str | Path | None = None) -> Path:
    """Download the 3 pinned potion-code-16M files into ``dest_dir``, checksum-gated + atomic.

    Fail-closed contract (supply-chain-hardening H2/H3): each file is streamed with a byte cap +
    timeout, verified against a hard-coded SHA-256 pin from a PINNED HF revision (``_HF_REVISION``,
    never ``main``) BEFORE anything lands at ``dest_dir``. On any download failure or checksum
    mismatch, the temp download directory is discarded and :class:`BackendExecutionError` is
    raised -- no partial or unverified file is ever left where :func:`load_dense_model` would find
    it.

    The final install step (moving the verified temp directory to ``dest_dir``) is a single
    ``os.replace`` -- atomic on both POSIX and Windows PROVIDED ``dest_dir`` does not already
    exist. If ``dest_dir`` already holds a previous install (a re-fetch), it is removed
    immediately before the replace: ``os.replace`` cannot atomically overwrite a non-empty
    directory on Windows (verified empirically: ``PermissionError [WinError 5] Access is
    denied``), so a plain overwrite is not available cross-platform. This narrows, but does not
    eliminate, the crash window between the rmtree and the replace; the new copy is fully
    verified before the old one is ever touched, and a re-run of ``--fetch`` is idempotent.

    Mirrors :func:`~tensor_grep.core.retrieval_late.fetch_late_model` exactly (see that module for
    the original design note); NEVER called automatically at query time -- fetch is an explicit
    user action only (``python -m tensor_grep.core.retrieval_dense --fetch``).
    """
    dest = Path(dest_dir) if dest_dir is not None else default_model_dir()
    dest.parent.mkdir(parents=True, exist_ok=True)

    tmp_dir = tempfile.mkdtemp(dir=str(dest.parent), prefix=".tg-semantic-fetch-")
    tmp_path = Path(tmp_dir)
    try:
        for filename, (expected_sha256, expected_size) in _FETCH_MANIFEST.items():
            url = f"{_HF_RESOLVE_BASE}/{filename}"
            try:
                data = _download_bounded(
                    url, max_bytes=_MAX_DOWNLOAD_BYTES, timeout_s=_DOWNLOAD_TIMEOUT_S
                )
            except Exception as exc:
                raise BackendExecutionError(
                    f"dense model fetch failed downloading {filename} from {url}: {exc}"
                ) from exc

            actual_sha256 = hashlib.sha256(data).hexdigest()
            if actual_sha256 != expected_sha256 or len(data) != expected_size:
                raise BackendExecutionError(
                    f"dense model fetch checksum mismatch for {filename}: expected "
                    f"sha256={expected_sha256} size={expected_size}, got "
                    f"sha256={actual_sha256} size={len(data)} -- refusing to install (the fetch "
                    "is PINNED to a fixed HF revision and must never silently accept changed "
                    "content)"
                )
            (tmp_path / filename).write_bytes(data)

        if dest.exists():
            shutil.rmtree(dest)
        os.replace(tmp_path, dest)
    finally:
        # A no-op if the `os.replace` above already moved `tmp_path` away (success path);
        # cleans up the partial download on any failure path (checksum mismatch, network error).
        shutil.rmtree(tmp_path, ignore_errors=True)
    return dest


def _fetch_cli(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m tensor_grep.core.retrieval_dense --fetch``."""
    parser = argparse.ArgumentParser(
        prog="python -m tensor_grep.core.retrieval_dense",
        description=(
            "Fetch the pinned potion-code-16M dense-embedding model files (checksum-verified)."
        ),
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Download the 3 pinned model files to the model cache directory.",
    )
    parser.add_argument(
        "--model-dir",
        default=None,
        help="Override the fetch destination (else TG_SEMANTIC_MODEL_DIR, or the default cache dir).",
    )
    args = parser.parse_args(argv)
    if not args.fetch:
        parser.print_help()
        return 2
    try:
        dest = fetch_dense_model(args.model_dir)
    except Exception as exc:
        print(f"tg: dense model fetch failed: {exc}", file=sys.stderr)
        return 1
    print(f"tg: dense model fetched to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_fetch_cli())
