"""Deterministic 4-way multi-language retrieval bakeoff isolating chunking and tokenization."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from tensor_grep.core.reranker import HYBRID_INDEX_REL_PATH, hybrid_rerank
from tensor_grep.core.retrieval_bm25 import Bm25Index
from tensor_grep.core.retrieval_chunker import Chunk, chunk_file
from tensor_grep.core.retrieval_scoring import mean_reciprocal_rank_at_k, recall_at_k


@dataclass(frozen=True)
class BakeoffCase:
    query: str
    relevant_file: str
    anchor_line_hint: str
    expected_scope_snippets: tuple[str, ...]


def _write_multilang_eval_corpus(root: Path) -> list[str]:
    files: dict[str, str] = {
        "auth/jwt_validator.py": (
            "import hmac\nimport hashlib\n\n"
            + "".join(
                f"def padding_helper_{i}(v: int) -> int:\n    return v + {i}\n\n" for i in range(6)
            )
            + "def verifyJwtTokenSignature(raw_token: str, secret_key: bytes) -> bool:\n"
            "    header, payload, sig = raw_token.split('.')\n"
            "    digest = hmac.new(secret_key, f'{header}.{payload}'.encode(), hashlib.sha256).hexdigest()\n"
            "    return hmac.compare_digest(digest, sig)\n\n"
            + "".join(
                f"def trailing_stub_{i}(v: int) -> int:\n    return v - {i}\n\n" for i in range(6)
            )
        ),
        "auth/jwt_decoy.py": (
            "def validate_signature_header():\n    return 'verify'\n\n"
            + "".join(f"def noise_{i}():\n    return 'session_{i}'\n\n" for i in range(10))
        ),
        "net/http_client.ts": (
            "export interface RequestOpts { timeoutMs: number }\n\n"
            + "".join(
                f"export function padClient_{i}(n: number): number {{ return n + {i}; }}\n"
                for i in range(8)
            )
            + "export class RetryableHttpClient {\n"
            "  async parseHTTPResponse(payload: string, statusCode: number): Promise<Record<string, unknown>> {\n"
            "    if (statusCode >= 500) {\n"
            "      throw new Error('upstream failure');\n"
            "    }\n"
            "    const parsed = JSON.parse(payload);\n"
            "    const normalized = { ok: true, statusCode, body: parsed };\n"
            "    const audited = { ...normalized, checked: true };\n"
            "    return audited;\n"
            "  }\n"
            "}\n"
        ),
        "net/http_noise.ts": (
            "export const defaultTimeout = 5000;\n"
            + "".join(
                f"export function logHttp_{i}(): string {{ return 'response'; }}\n"
                for i in range(10)
            )
        ),
        "engine/rate_limiter.rs": (
            "use std::collections::VecDeque;\n\n"
            + "".join(f"pub fn filler_metric_{i}(v: u64) -> u64 {{ v + {i} }}\n" for i in range(8))
            + "pub struct SlidingWindowRateLimiter {\n"
            "    capacity: usize,\n"
            "    timestamps: VecDeque<u64>,\n"
            "}\n\n"
            "impl SlidingWindowRateLimiter {\n"
            "    pub fn allow_request(&mut self, now_ms: u64, window_ms: u64) -> bool {\n"
            "        while let Some(&ts) = self.timestamps.front() {\n"
            "            if now_ms.saturating_sub(ts) > window_ms { self.timestamps.pop_front(); } else { break; }\n"
            "        }\n"
            "        if self.timestamps.len() >= self.capacity { return false; }\n"
            "        self.timestamps.push_back(now_ms);\n"
            "        true\n"
            "    }\n"
            "}\n"
        ),
        "engine/retry_backoff.go": (
            'package engine\n\nimport "time"\n\n'
            + "".join(f"func stubMetric{i}(x int) int {{ return x + {i} }}\n" for i in range(8))
            + "func ComputeExponentialBackoffDelay(attempt int, baseDelay time.Duration) time.Duration {\n"
            "\tif attempt <= 0 {\n"
            "\t\treturn baseDelay\n"
            "\t}\n"
            "\tmultiplier := 1 << uint(attempt)\n"
            "\tdelay := baseDelay * time.Duration(multiplier)\n"
            "\tmaxCap := baseDelay * 64\n"
            "\tif delay > maxCap {\n"
            "\t\treturn maxCap\n"
            "\t}\n"
            "\treturn delay\n"
            "}\n"
        ),
        "billing/tax_service.py": (
            "def calculate_sales_tax(subtotal_cents: int, rate_bps: int) -> int:\n"
            "    return (subtotal_cents * rate_bps) // 10_000\n\n"
            "def sales_tax_calculate_summary(items: list[int]) -> int:\n"
            "    return sum(items)\n"
        ),
        "storage/checkpoint_atomic.rs": (
            "pub fn publish_atomic_checkpoint(dir: &str, name: &str) -> bool {\n"
            '    let _path = format!("{dir}/{name}");\n'
            "    true\n"
            "}\n"
        ),
    }

    written: list[str] = []
    for rel, content in sorted(files.items()):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(str(path))
    return written


EVAL_CASES: tuple[BakeoffCase, ...] = (
    BakeoffCase(
        query="verify jwt token signature",
        relevant_file="auth/jwt_validator.py",
        anchor_line_hint="verifyJwtTokenSignature",
        expected_scope_snippets=(
            "def verifyJwtTokenSignature(",
            "hmac.compare_digest(digest, sig)",
        ),
    ),
    BakeoffCase(
        query="parse http response",
        relevant_file="net/http_client.ts",
        anchor_line_hint="parseHTTPResponse",
        expected_scope_snippets=(
            "async parseHTTPResponse(",
            "throw new Error('upstream failure');",
            "return audited;",
        ),
    ),
    BakeoffCase(
        query="sliding window rate limiter",
        relevant_file="engine/rate_limiter.rs",
        anchor_line_hint="SlidingWindowRateLimiter",
        expected_scope_snippets=(
            "pub struct SlidingWindowRateLimiter",
            "timestamps: VecDeque<u64>,",
        ),
    ),
    BakeoffCase(
        query="exponential backoff delay",
        relevant_file="engine/retry_backoff.go",
        anchor_line_hint="ComputeExponentialBackoffDelay",
        expected_scope_snippets=(
            "func ComputeExponentialBackoffDelay(",
            "return delay",
        ),
    ),
    BakeoffCase(
        query="calculate_sales_tax",
        relevant_file="billing/tax_service.py",
        anchor_line_hint="calculate_sales_tax",
        expected_scope_snippets=(
            "def calculate_sales_tax(",
            "return (subtotal_cents * rate_bps) // 10_000",
        ),
    ),
    BakeoffCase(
        query="publish atomic checkpoint",
        relevant_file="storage/checkpoint_atomic.rs",
        anchor_line_hint="publish_atomic_checkpoint",
        expected_scope_snippets=(
            "pub fn publish_atomic_checkpoint(",
            "true",
        ),
    ),
)


class _BaselineWordBm25Index(Bm25Index):
    """Pre-enhancement baseline tokenizer (no exact compound tokens, no acronym split)."""

    def __init__(self, chunks: list[Chunk]) -> None:
        import math
        from collections import Counter

        self.chunks = list(chunks)
        self.k1 = 1.5
        self.b = 0.75

        def baseline_terms(text: str) -> list[str]:
            normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
            normalized = normalized.replace("_", " ").replace("-", " ")
            return [tok.lower() for tok in re.findall(r"[A-Za-z0-9]+", normalized) if tok]

        self._baseline_terms = baseline_terms
        doc_terms = [baseline_terms(c.text) for c in self.chunks]
        self._tf = [Counter(terms) for terms in doc_terms]
        self._doc_len = [len(terms) for terms in doc_terms]
        n = len(self.chunks)
        self._avgdl = (sum(self._doc_len) / n) if n else 0.0
        df: Counter[str] = Counter()
        for terms in doc_terms:
            for term in set(terms):
                df[term] += 1
        self._idf = {
            term: math.log(1.0 + (n - freq + 0.5) / (freq + 0.5)) for term, freq in df.items()
        }

    def query(self, query: str, *, top_k: int = 10) -> list[tuple[int, float]]:
        if not self.chunks or self._avgdl == 0.0:
            return []
        unique_terms = list(dict.fromkeys(self._baseline_terms(query)))
        if not unique_terms:
            return []
        scored: dict[int, float] = {}
        for i, tf in enumerate(self._tf):
            doc_len = self._doc_len[i]
            score = 0.0
            for term in unique_terms:
                freq = tf.get(term, 0)
                if freq == 0:
                    continue
                idf = self._idf.get(term, 0.0)
                denom = freq + self.k1 * (1.0 - self.b + self.b * doc_len / self._avgdl)
                score += idf * (freq * (self.k1 + 1.0)) / denom
            if score > 0.0:
                scored[i] = score
        return sorted(scored.items(), key=lambda item: (-item[1], item[0]))[:top_k]


def _score_index(root: Path, index: Bm25Index) -> tuple[float, float]:
    recalls: list[float] = []
    mrrs: list[float] = []
    for case in EVAL_CASES:
        hits = index.query(case.query, top_k=10)
        ranked_files: list[str] = []
        seen: set[str] = set()
        for idx, _score in hits:
            rel = Path(index.chunks[idx].file_path).relative_to(root).as_posix()
            if rel not in seen:
                seen.add(rel)
                ranked_files.append(rel)
        relevant = {case.relevant_file}
        recalls.append(recall_at_k(ranked_files, relevant, top_k=5))
        mrrs.append(mean_reciprocal_rank_at_k(ranked_files, relevant, top_k=5))
    return sum(recalls) / len(recalls), sum(mrrs) / len(mrrs)


def test_cast_plus_identifier_bm25_bakeoff_and_hybrid_index_size_cap(tmp_path: Path) -> None:
    corpus_files = _write_multilang_eval_corpus(tmp_path / "repo")
    repo_root = tmp_path / "repo"

    fixed_chunks: list[Chunk] = []
    cast_chunks: list[Chunk] = []
    for file_path in corpus_files:
        fixed_chunks.extend(
            chunk_file(file_path, chunk_size=8, overlap=2, chunk_mode="fixed-window")
        )
        cast_chunks.extend(chunk_file(file_path, chunk_size=8, overlap=2, chunk_mode="structural"))

    # 4-way matrix isolating chunker (fixed-window vs cAST) and tokenizer (legacy vs identifier-BM25).
    arm_fixed_legacy = _BaselineWordBm25Index(fixed_chunks)
    arm_cast_legacy = _BaselineWordBm25Index(cast_chunks)
    arm_fixed_ident = Bm25Index(fixed_chunks)
    arm_cast_ident = Bm25Index(cast_chunks)

    fixed_legacy_recall5, fixed_legacy_mrr5 = _score_index(repo_root, arm_fixed_legacy)
    cast_legacy_recall5, cast_legacy_mrr5 = _score_index(repo_root, arm_cast_legacy)
    fixed_ident_recall5, fixed_ident_mrr5 = _score_index(repo_root, arm_fixed_ident)
    cast_ident_recall5, cast_ident_mrr5 = _score_index(repo_root, arm_cast_ident)

    assert cast_ident_recall5 >= fixed_legacy_recall5, (
        f"cAST + identifier-BM25 Recall@5 regressed vs fixed+legacy: "
        f"{cast_ident_recall5:.4f} < {fixed_legacy_recall5:.4f}"
    )
    assert cast_ident_mrr5 >= fixed_legacy_mrr5, (
        f"cAST + identifier-BM25 MRR@5 regressed vs fixed+legacy: "
        f"{cast_ident_mrr5:.4f} < {fixed_legacy_mrr5:.4f}"
    )
    assert cast_ident_recall5 >= fixed_ident_recall5
    assert cast_ident_mrr5 >= fixed_ident_mrr5
    assert cast_ident_recall5 >= cast_legacy_recall5
    assert cast_ident_mrr5 >= cast_legacy_mrr5
    assert cast_ident_recall5 == 1.0
    assert cast_ident_mrr5 > 0.8

    # Verify cAST chunks preserve complete declaration + body scopes intact inside one top chunk,
    # whereas fixed-window splits multi-line functions across chunks.
    fixed_split_count = 0
    for case in EVAL_CASES:
        target_path = str(repo_root / case.relevant_file)
        hits = arm_cast_ident.query(case.query, top_k=5)
        top_chunk = cast_chunks[hits[0][0]]
        assert top_chunk.file_path == target_path
        assert case.anchor_line_hint in top_chunk.text
        for snippet in case.expected_scope_snippets:
            assert snippet in top_chunk.text, (
                f"cAST failed to keep {snippet!r} intact in top chunk for {case.relevant_file}: "
                f"{top_chunk.text!r}"
            )

        fixed_target_chunks = [c for c in fixed_chunks if c.file_path == target_path]
        if not any(
            all(snippet in c.text for snippet in case.expected_scope_snippets)
            for c in fixed_target_chunks
        ):
            fixed_split_count += 1
    assert fixed_split_count >= 1, "expected fixed-window to split at least one target scope"

    # Persist hybrid_v1/index.sqlite3 over cAST chunks and verify bounded size & chunk scaling.
    assert len(cast_chunks) <= len(fixed_chunks) * 2
    order = hybrid_rerank("verify jwt token signature", cast_chunks, cache_root=repo_root)
    assert order
    db_path = repo_root / HYBRID_INDEX_REL_PATH
    assert db_path.is_file()
    db_bytes = db_path.stat().st_size
    assert db_bytes <= 15 * 1024 * 1024
    assert db_bytes <= max(256 * 1024, len(cast_chunks) * 16 * 1024)
