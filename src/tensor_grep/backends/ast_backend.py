import hashlib
import json
import logging
import os
import re
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any, ClassVar

from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.core.config import SearchConfig, configured_positive_int, validate_max_count
from tensor_grep.core.lang_suffixes import JS_TS_SUFFIXES, TS_SUFFIXES
from tensor_grep.core.result import MatchLine, SearchResult, split_source_lines

logger = logging.getLogger(__name__)

_DEFAULT_PARSED_SOURCE_CACHE_MAX_BYTES = 64 * 1024 * 1024
_PARSED_SOURCE_CACHE_ENTRY_SIZE_CALIBRATION_MULTIPLIER = 3
_AST_QUERY_CACHE_MAX_ENTRIES_ENV = "TENSOR_GREP_AST_QUERY_CACHE_MAX_ENTRIES"
_AST_NODE_INDEX_CACHE_MAX_ENTRIES_ENV = "TENSOR_GREP_AST_NODE_INDEX_CACHE_MAX_ENTRIES"
_DEFAULT_AST_QUERY_CACHE_MAX_ENTRIES = 256
_DEFAULT_AST_NODE_INDEX_CACHE_MAX_ENTRIES = 512

# M16 F2: persisted-cache schema discriminators. Legacy caches (written before
# the span plumbing) store line numbers ONLY — distinct same-line AST nodes
# collapse, so composite-rule union accounting would undercount on a cache hit.
# A cache whose discriminator is absent/old is treated as a miss (rebuilt from
# the current tree). Bump together with any match-shape change.
# Format 3: display text is split on LF only and decoded with errors="replace" (K1.5); format-2
# entries may carry text shifted by a form feed, so they are rebuilt. The node-type index holds
# no display text and keeps its format.
_RESULT_CACHE_FORMAT = 3
_NODE_TYPE_INDEX_FORMAT = 2
NodeSpan = tuple[int, int, int]  # (line, start_byte, end_byte)

# Derived from the single-source suffix sets (core/lang_suffixes.py, which imports nothing from
# tensor_grep); `.tsx` is its own tree-sitter grammar, so it is split out of the TS set.
_AST_EXTENSION_LANGUAGES = {
    **dict.fromkeys(JS_TS_SUFFIXES - TS_SUFFIXES, "javascript"),  # .js .jsx .mjs .cjs
    **dict.fromkeys(TS_SUFFIXES - {".tsx"}, "typescript"),  # .ts .mts .cts
    ".tsx": "tsx",
}


def _decode_source_lines(source_bytes: bytes) -> list[str]:
    # Split on "\n" only (tree-sitter rows); undecodable bytes only affect display text.
    text = source_bytes.decode("utf-8", errors="replace")
    return [ln[:-1] if ln.endswith("\r") else ln for ln in split_source_lines(text)]


FileSignature = tuple[int, int, int, int, int, str]
ParsedSourceCacheEntry = tuple[FileSignature, bytes, list[str], Any, int]
NodeTypeIndexCacheEntry = tuple[FileSignature, dict[str, list[NodeSpan]]]


_AST_LANGUAGE_ALIASES = {
    "bash": "bash",
    "sh": "bash",
    "c": "c",
    "cc": "cpp",
    "c++": "cpp",
    "cpp": "cpp",
    "cxx": "cpp",
    "c-sharp": "csharp",
    "c#": "csharp",
    "c_sharp": "csharp",
    "cs": "csharp",
    "csharp": "csharp",
    "css": "css",
    "elixir": "elixir",
    "ex": "elixir",
    "go": "go",
    "golang": "go",
    "haskell": "haskell",
    "hs": "haskell",
    "hcl": "hcl",
    "html": "html",
    "java": "java",
    "python": "python",
    "py": "python",
    "javascript": "javascript",
    "jsx": "javascript",
    "js": "javascript",
    "json": "json",
    "kotlin": "kotlin",
    "kt": "kotlin",
    "lua": "lua",
    "nix": "nix",
    "php": "php",
    "ruby": "ruby",
    "rb": "ruby",
    "scala": "scala",
    "sol": "solidity",
    "solidity": "solidity",
    "swift": "swift",
    "typescript": "typescript",
    "ts": "typescript",
    "tsx": "tsx",
    "rust": "rust",
    "rs": "rust",
    "yaml": "yaml",
    "yml": "yaml",
}
_SUPPORTED_AST_LANGUAGES = (
    "bash",
    "c",
    "cpp",
    "csharp",
    "css",
    "elixir",
    "go",
    "haskell",
    "hcl",
    "html",
    "java",
    "javascript",
    "json",
    "kotlin",
    "lua",
    "nix",
    "php",
    "python",
    "ruby",
    "rust",
    "scala",
    "solidity",
    "swift",
    "typescript",
    "tsx",
    "yaml",
)
_NATIVE_AST_LANGUAGES = ("python", "javascript", "typescript", "tsx", "rust")


def normalize_ast_language(language: object | None, *, default: str = "python") -> str:
    """Normalize supported ast-grep language names to tg internal identifiers."""
    raw_language = default if language is None or not str(language).strip() else str(language)
    normalized = _AST_LANGUAGE_ALIASES.get(raw_language.strip().lower())
    if normalized is None:
        supported = ", ".join(_SUPPORTED_AST_LANGUAGES)
        raise ValueError(
            f"Unsupported AST language {raw_language}. Supported languages: {supported}."
        )
    return normalized


def is_native_ast_language(language: object | None) -> bool:
    """Return whether tg's in-process tree-sitter backend can parse the language."""
    try:
        normalized = normalize_ast_language(language)
    except ValueError:
        return False
    return normalized in _NATIVE_AST_LANGUAGES


def get_supported_languages() -> list[str]:
    """Return language identifiers supported by tg AST surfaces."""
    return list(_SUPPORTED_AST_LANGUAGES)


class AstBackend(ComputeBackend):
    """
    A native, in-process structural-search backend: parses source code into an Abstract Syntax
    Tree (AST) using tree-sitter and matches tree-sitter queries directly against the parsed
    tree (or a cached node-type index for simple single-node-type patterns). Pure CPU, no
    torch/GPU dependency -- see ``is_available()``.
    """

    _shared_parsers: ClassVar[dict[str, Any]] = {}
    _shared_queries: ClassVar[OrderedDict[tuple[str, str], Any]] = OrderedDict()
    _shared_parsed_source_cache: ClassVar[OrderedDict[tuple[str, str], ParsedSourceCacheEntry]] = (
        OrderedDict()
    )
    _shared_parsed_source_cache_bytes: ClassVar[int] = 0
    _shared_node_type_index_cache: ClassVar[
        OrderedDict[tuple[str, str], NodeTypeIndexCacheEntry]
    ] = OrderedDict()

    def __init__(self) -> None:
        self._parsers = self._shared_parsers
        self._queries = self._shared_queries
        self._parsed_source_cache = self._shared_parsed_source_cache
        self._node_type_index_cache = self._shared_node_type_index_cache

    @classmethod
    def _clear_shared_caches(cls) -> None:
        cls._shared_parsers.clear()
        cls._shared_queries.clear()
        cls._shared_parsed_source_cache.clear()
        cls._shared_parsed_source_cache_bytes = 0
        cls._shared_node_type_index_cache.clear()

    @staticmethod
    def _configured_positive_int(env_var: str, default: int) -> int:
        return configured_positive_int(env_var, default)

    @classmethod
    def _query_cache_max_entries(cls) -> int:
        return cls._configured_positive_int(
            _AST_QUERY_CACHE_MAX_ENTRIES_ENV,
            _DEFAULT_AST_QUERY_CACHE_MAX_ENTRIES,
        )

    @classmethod
    def _node_index_cache_max_entries(cls) -> int:
        return cls._configured_positive_int(
            _AST_NODE_INDEX_CACHE_MAX_ENTRIES_ENV,
            _DEFAULT_AST_NODE_INDEX_CACHE_MAX_ENTRIES,
        )

    @classmethod
    def _remember_node_type_index(
        cls,
        cache_key: tuple[str, str],
        cache_entry: NodeTypeIndexCacheEntry,
    ) -> None:
        cls._shared_node_type_index_cache.pop(cache_key, None)
        cls._shared_node_type_index_cache[cache_key] = cache_entry
        while len(cls._shared_node_type_index_cache) > cls._node_index_cache_max_entries():
            cls._shared_node_type_index_cache.popitem(last=False)

    def _is_persistent_cache_enabled(self) -> bool:
        return os.environ.get("TENSOR_GREP_AST_CACHE", "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

    def _get_persistent_cache_dir(self) -> Path:
        override = os.environ.get("TENSOR_GREP_AST_CACHE_DIR")
        if override:
            return Path(override).expanduser().resolve()
        if os.name == "nt":
            local_appdata = os.environ.get("LOCALAPPDATA")
            if local_appdata:
                return Path(local_appdata) / "tensor-grep" / "ast-cache"
        xdg_cache_home = os.environ.get("XDG_CACHE_HOME")
        if xdg_cache_home:
            return Path(xdg_cache_home) / "tensor-grep" / "ast-cache"
        return Path.home() / ".cache" / "tensor-grep" / "ast-cache"

    @staticmethod
    def _signature_from_stat(stat_result: os.stat_result, content_sha256: str) -> FileSignature:
        return (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_mtime_ns,
            getattr(stat_result, "st_ctime_ns", int(stat_result.st_ctime * 1_000_000_000)),
            stat_result.st_size,
            content_sha256,
        )

    def _build_file_signature(self, file_path: str) -> FileSignature:
        with open(file_path, "rb") as handle:
            stat_result = os.fstat(handle.fileno())
            digest = hashlib.sha256()
            while chunk := handle.read(65536):
                digest.update(chunk)
        return self._signature_from_stat(stat_result, digest.hexdigest())

    def _get_parsed_source_cache_limit_bytes(self) -> int:
        raw_limit = os.environ.get("TENSOR_GREP_AST_PARSED_SOURCE_CACHE_MAX_BYTES")
        if raw_limit is None:
            return _DEFAULT_PARSED_SOURCE_CACHE_MAX_BYTES

        try:
            return max(int(raw_limit), 0)
        except ValueError:
            logger.debug(
                "Ignoring invalid TENSOR_GREP_AST_PARSED_SOURCE_CACHE_MAX_BYTES=%r",
                raw_limit,
            )
            return _DEFAULT_PARSED_SOURCE_CACHE_MAX_BYTES

    def _estimate_parsed_source_cache_entry_size(self, source_bytes: bytes) -> int:
        # The cache stores more than raw source bytes: we also retain a decoded
        # splitlines() list plus a tree-sitter tree wrapper/native tree.
        # A 3x multiplier keeps the tracked size within the observed ~2-4x real
        # memory footprint while preserving a cheap O(1) estimator on the hot path.
        return len(source_bytes) * _PARSED_SOURCE_CACHE_ENTRY_SIZE_CALIBRATION_MULTIPLIER

    def _discard_cached_parsed_source(self, cache_key: tuple[str, str]) -> None:
        cached = self._parsed_source_cache.pop(cache_key, None)
        if cached is None:
            return

        self.__class__._shared_parsed_source_cache_bytes = max(
            0,
            self.__class__._shared_parsed_source_cache_bytes - cached[4],
        )

    def _get_cached_parsed_source_entry_with_signature(
        self, file_path: str, lang: str
    ) -> tuple[FileSignature, bytes, list[str], Any] | None:
        cache_key = (file_path, lang)
        cache_signature = self._build_file_signature(file_path)
        cached = self._parsed_source_cache.get(cache_key)
        if cached is None:
            return None
        if cached[0] != cache_signature:
            self._discard_cached_parsed_source(cache_key)
            return None

        self._parsed_source_cache.move_to_end(cache_key)
        return cached[0], cached[1], cached[2], cached[3]

    def _get_cached_parsed_source_entry(
        self, file_path: str, lang: str
    ) -> tuple[bytes, list[str], Any] | None:
        cached = self._get_cached_parsed_source_entry_with_signature(file_path, lang)
        if cached is None:
            return None
        return cached[1], cached[2], cached[3]

    def _store_parsed_source_cache_entry(
        self,
        file_path: str,
        lang: str,
        cache_signature: FileSignature,
        source_bytes: bytes,
        lines: list[str],
        tree: Any,
    ) -> None:
        cache_limit_bytes = self._get_parsed_source_cache_limit_bytes()
        cache_key = (file_path, lang)

        self._discard_cached_parsed_source(cache_key)

        entry_size = self._estimate_parsed_source_cache_entry_size(source_bytes)
        if cache_limit_bytes <= 0 or entry_size > cache_limit_bytes:
            return

        self._parsed_source_cache[cache_key] = (
            cache_signature,
            source_bytes,
            lines,
            tree,
            entry_size,
        )
        self._parsed_source_cache.move_to_end(cache_key)
        self.__class__._shared_parsed_source_cache_bytes += entry_size

        while self.__class__._shared_parsed_source_cache_bytes > cache_limit_bytes:
            _, evicted = self._parsed_source_cache.popitem(last=False)
            self.__class__._shared_parsed_source_cache_bytes = max(
                0,
                self.__class__._shared_parsed_source_cache_bytes - evicted[4],
            )

    def _is_simple_node_type_pattern(self, pattern: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pattern.strip()))

    def _get_node_index_cache_path(self, file_path: str, lang: str) -> Path:
        digest = hashlib.sha256(f"{Path(file_path).resolve()}::{lang}".encode()).hexdigest()
        return self._get_persistent_cache_dir() / lang / "node-index" / f"{digest}.json"

    def _get_result_cache_path(
        self,
        file_path: str,
        lang: str,
        pattern: str,
        *,
        invert_match: bool = False,
        word_regexp: bool = False,
    ) -> Path:
        # M8 audit: the persistent cache key must include the match-semantics flags so a cached
        # non-inverted result can never be served to an inverted query (and vice versa).
        digest = hashlib.sha256(
            (
                f"{Path(file_path).resolve()}::{lang}::{pattern}::v={invert_match}::w={word_regexp}"
            ).encode()
        ).hexdigest()
        return self._get_persistent_cache_dir() / lang / f"{digest}.json"

    def _load_persistent_cached_result(
        self,
        file_path: str,
        lang: str,
        pattern: str,
        *,
        invert_match: bool = False,
        word_regexp: bool = False,
    ) -> SearchResult | None:
        if not self._is_persistent_cache_enabled():
            return None

        cache_path = self._get_result_cache_path(
            file_path,
            lang,
            pattern,
            invert_match=invert_match,
            word_regexp=word_regexp,
        )
        if not cache_path.exists():
            return None

        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

        if not isinstance(payload, dict):
            return None

        signature = payload.get("file_signature")
        if signature != list(self._build_file_signature(file_path)):
            return None

        # M16 F2: legacy result caches (no discriminator / old shape) carry line
        # numbers only — distinct same-line nodes collapse, undercounting a
        # composite union on a cache hit. Treat them as a miss (rebuild).
        if payload.get("format") != _RESULT_CACHE_FORMAT:
            return None

        matches_payload = payload.get("matches", [])
        if not isinstance(matches_payload, list):
            return None

        matches = []
        for match in matches_payload:
            if not isinstance(match, dict):
                return None
            try:
                raw_start_byte = match.get("start_byte")
                raw_end_byte = match.get("end_byte")
                raw_line_number = match["line_number"]
                if (
                    isinstance(raw_line_number, bool)
                    or not isinstance(raw_line_number, int)
                    or raw_line_number < 1
                    or (
                        raw_start_byte is not None
                        and (
                            isinstance(raw_start_byte, bool)
                            or not isinstance(raw_start_byte, int)
                            or raw_start_byte < 0
                        )
                    )
                    or (
                        raw_end_byte is not None
                        and (
                            isinstance(raw_end_byte, bool)
                            or not isinstance(raw_end_byte, int)
                            or raw_end_byte < 0
                        )
                    )
                    or (
                        raw_start_byte is not None
                        and raw_end_byte is not None
                        and raw_end_byte < raw_start_byte
                    )
                ):
                    return None
                start_byte = raw_start_byte
                end_byte = raw_end_byte
                line_number = raw_line_number
                text = str(match["text"])
                match_file = str(match["file"])
            except (KeyError, TypeError, ValueError):
                return None
            matches.append(
                MatchLine(
                    line_number=line_number,
                    text=text,
                    file=match_file,
                    start_byte=start_byte,
                    end_byte=end_byte,
                    citation_matched=True,
                )
            )

        raw_total_files = payload.get("total_files", 0)
        raw_total_matches = payload.get("total_matches", len(matches))
        if (
            isinstance(raw_total_files, bool)
            or not isinstance(raw_total_files, int)
            or raw_total_files < 0
            or isinstance(raw_total_matches, bool)
            or not isinstance(raw_total_matches, int)
            or raw_total_matches < 0
        ):
            return None

        return SearchResult(
            matches=matches,
            total_files=raw_total_files,
            total_matches=raw_total_matches,
            routing_backend="AstBackend",
            routing_reason="ast_structural_match_cached",
            routing_distributed=False,
            routing_worker_count=1,
        )

    def _resolve_persist_signature(
        self,
        file_path: str,
        lang: str,
        source_signature: FileSignature | None,
    ) -> FileSignature | None:
        if source_signature is None:
            return self._build_file_signature(file_path)
        try:
            current_sig: FileSignature | None = self._build_file_signature(file_path)
        except OSError:
            current_sig = None
        if current_sig != source_signature:
            cache_key = (file_path, lang)
            self._node_type_index_cache.pop(cache_key, None)
            self._discard_cached_parsed_source(cache_key)
            return None
        return source_signature

    def _write_json_cache_atomically(
        self,
        cache_path: Path,
        payload: dict[str, Any],
        file_path: str,
        cache_label: str,
    ) -> None:
        tmp_path: Path | None = None
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=cache_path.parent,
                prefix=f".{cache_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(json.dumps(payload, indent=2, sort_keys=True))
            os.replace(tmp_path, cache_path)
        except OSError:
            logger.debug("Failed to write %s for %s", cache_label, file_path, exc_info=True)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _persist_result_cache(
        self,
        file_path: str,
        lang: str,
        pattern: str,
        result: SearchResult,
        *,
        invert_match: bool = False,
        word_regexp: bool = False,
        source_signature: FileSignature | None = None,
    ) -> None:
        if not self._is_persistent_cache_enabled() and source_signature is None:
            return

        sig = self._resolve_persist_signature(file_path, lang, source_signature)
        if sig is None or not self._is_persistent_cache_enabled():
            return

        cache_path = self._get_result_cache_path(
            file_path,
            lang,
            pattern,
            invert_match=invert_match,
            word_regexp=word_regexp,
        )
        payload = {
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": list(sig),
            "total_files": result.total_files,
            "total_matches": result.total_matches,
            "matches": [
                {
                    "line_number": match.line_number,
                    "text": match.text,
                    "file": match.file,
                    # M16 F2: carry the node byte spans so a cache hit keeps the
                    # same node-level identity a live search would have produced.
                    "start_byte": match.start_byte,
                    "end_byte": match.end_byte,
                }
                for match in result.matches
            ],
        }
        self._write_json_cache_atomically(cache_path, payload, file_path, "AST persistent cache")

    def _build_node_type_index(self, root_node: Any) -> dict[str, list[NodeSpan]]:
        # audit B3: convert recursive DFS to explicit stack to avoid RecursionError on
        # deeply-nested ASTs (e.g. long chained expressions or auto-generated code).
        # M16 F2: index by (line, start_byte, end_byte) SPAN, not line alone --
        # two distinct nodes of the same type on one line are two matches.
        node_type_index: dict[str, set[NodeSpan]] = {}
        stack = [root_node]
        while stack:
            node = stack.pop()
            start_point = getattr(node, "start_point", None)
            start_byte = getattr(node, "start_byte", None)
            end_byte = getattr(node, "end_byte", None)
            if start_point is None or start_byte is None or end_byte is None:
                # Defensive: nodes without a byte span (e.g. a synthetic root in
                # unit fixtures) contribute nothing but their children still do.
                stack.extend(reversed(getattr(node, "children", [])))
                continue
            node_type_index.setdefault(node.type, set()).add((
                start_point[0] + 1,
                start_byte,
                end_byte,
            ))
            # Push children in reverse order so leftmost child is processed first.
            stack.extend(reversed(node.children))
        return {node_type: sorted(spans) for node_type, spans in node_type_index.items()}

    def _load_persistent_node_type_index(
        self,
        file_path: str,
        lang: str,
        *,
        expected_signature: FileSignature | None = None,
    ) -> dict[str, list[NodeSpan]] | None:
        cache_key = (file_path, lang)
        cache_signature = (
            expected_signature
            if expected_signature is not None
            else self._build_file_signature(file_path)
        )
        cached = self._node_type_index_cache.get(cache_key)
        if cached and cached[0] == cache_signature:
            self._node_type_index_cache.move_to_end(cache_key)
            return cached[1]
        if cached:
            self._node_type_index_cache.pop(cache_key, None)

        if not self._is_persistent_cache_enabled():
            return None

        cache_path = self._get_node_index_cache_path(file_path, lang)
        if not cache_path.exists():
            return None

        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

        if not isinstance(payload, dict):
            return None

        if payload.get("file_signature") != list(cache_signature):
            return None

        # M16 F2: legacy index files store LINE numbers only, collapsing
        # distinct same-line nodes; treat them as a miss (rebuild by span).
        if payload.get("format") != _NODE_TYPE_INDEX_FORMAT:
            return None

        node_index = payload.get("node_type_index")
        if not isinstance(node_index, dict):
            return None

        normalized: dict[str, list[NodeSpan]] = {}
        for node_type, spans in node_index.items():
            if not isinstance(node_type, str) or not isinstance(spans, list):
                return None
            normalized_spans: list[NodeSpan] = []
            for span in spans:
                if (
                    not isinstance(span, list)
                    or len(span) != 3
                    or any(isinstance(value, bool) or not isinstance(value, int) for value in span)
                    or span[0] < 1
                    or span[1] < 0
                    or span[2] < span[1]
                ):
                    return None
                normalized_spans.append((int(span[0]), int(span[1]), int(span[2])))
            normalized[node_type] = sorted(normalized_spans)
        try:
            current_signature = self._build_file_signature(file_path)
        except OSError:
            return None
        if current_signature != cache_signature:
            return None
        self._remember_node_type_index(cache_key, (cache_signature, normalized))
        return normalized

    def _persist_node_type_index(
        self,
        file_path: str,
        lang: str,
        node_type_index: dict[str, list[NodeSpan]],
        *,
        source_signature: FileSignature | None = None,
    ) -> None:
        sig = self._resolve_persist_signature(file_path, lang, source_signature)
        if sig is None:
            return

        self._remember_node_type_index(
            (file_path, lang),
            (
                sig,
                node_type_index,
            ),
        )
        if not self._is_persistent_cache_enabled():
            return

        cache_path = self._get_node_index_cache_path(file_path, lang)
        payload = {
            "format": _NODE_TYPE_INDEX_FORMAT,
            "file_signature": list(sig),
            "node_type_index": node_type_index,
        }
        self._write_json_cache_atomically(cache_path, payload, file_path, "AST node index cache")

    @staticmethod
    def _cap_to_max_count(result: SearchResult, config: SearchConfig | None) -> SearchResult:
        """H6: cap `result` to `config.max_count`, matching cpu_backend/rust's
        per-file cap semantics (never return every match). Must only be applied
        to the value returned to the caller, AFTER any persistent-cache write --
        caching a pre-capped result would silently truncate a later query that
        requests a higher (or no) max_count for the same file/lang/pattern.
        """
        max_count = config.max_count if config else None
        if max_count is None or len(result.matches) <= max_count:
            return result
        result.matches = result.matches[:max_count]
        result.total_matches = len(result.matches)
        result.total_files = 1 if result.matches else 0
        return result

    def _build_matches_from_node_spans(
        self, file_path: str, lines: list[str], spans: list[NodeSpan], routing_reason: str
    ) -> SearchResult:
        # M16 F2: one MatchLine per distinct NODE SPAN — two nodes of the same
        # type on one line are two matches (composite-rule span identity).
        matches = [
            MatchLine(
                line_number=line_number,
                text=lines[line_number - 1],
                file=file_path,
                start_byte=start_byte,
                end_byte=end_byte,
                citation_matched=True,
            )
            for line_number, start_byte, end_byte in spans
            if 0 < line_number <= len(lines)
        ]
        matches.sort(key=lambda m: (m.line_number, m.start_byte or 0))
        return SearchResult(
            matches=matches,
            total_files=1 if matches else 0,
            total_matches=len(matches),
            routing_backend="AstBackend",
            routing_reason=routing_reason,
            routing_distributed=False,
            routing_worker_count=1,
        )

    def is_available(self) -> bool:
        """Check if tree-sitter is installed.

        AstBackend.search() is pure tree-sitter query matching -- it never touches torch,
        CUDA, or any graph-learning library (the dead GNN/tensor-graph path, `_ast_to_graph`,
        was audited as unreachable and removed). GPU/torch are therefore not part of this
        backend's availability contract; gating a fully-functional CPU backend behind an
        unrelated GPU dependency was itself the bug.
        """
        try:
            import importlib.util

            return importlib.util.find_spec("tree_sitter") is not None
        except ImportError:
            return False

    def _get_parser(self, lang: str) -> Any:
        import tree_sitter

        lang = normalize_ast_language(lang)
        if lang in self._parsers:
            return self._parsers[lang]

        parser = tree_sitter.Parser()
        try:
            if lang == "python":
                import tree_sitter_python

                parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_python.language()))
            elif lang == "javascript":
                import tree_sitter_javascript

                parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_javascript.language()))
            elif lang == "typescript":
                import tree_sitter_typescript

                parser = tree_sitter.Parser(
                    tree_sitter.Language(tree_sitter_typescript.language_typescript())
                )
            elif lang == "tsx":
                import tree_sitter_typescript

                parser = tree_sitter.Parser(
                    tree_sitter.Language(tree_sitter_typescript.language_tsx())
                )
            elif lang == "rust":
                import tree_sitter_rust

                parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_rust.language()))
            else:
                raise ValueError(
                    f"Language '{lang}' is supported by the ast-grep wrapper but not by "
                    "the native AstBackend."
                )
        except Exception as e:
            raise RuntimeError(f"Failed to load tree-sitter grammar for {lang}: {e}") from e

        self._parsers[lang] = parser
        return parser

    def _get_query(self, parser: Any, lang: str, pattern: str) -> Any:
        cache_key = (lang, pattern)
        if cache_key in self._queries:
            query = self._queries.pop(cache_key)
            self._queries[cache_key] = query
            return query

        query_source = f"({pattern}\n) @match"
        language = parser.language
        if hasattr(language, "query"):
            # tree-sitter < 0.25 (and test fakes): Language.query() builds the query.
            query = language.query(query_source)
        else:
            # tree-sitter >= 0.25 (0.26 is pinned): Language.query was REMOVED; the
            # tree_sitter.Query(language, source) constructor builds it, and a
            # QueryCursor executes it (mirrored at the capture site in search()).
            import tree_sitter

            query = tree_sitter.Query(language, query_source)
        self._queries.pop(cache_key, None)
        self._queries[cache_key] = query
        while len(self._queries) > self._query_cache_max_entries():
            self._queries.popitem(last=False)
        return query

    def validate_query(
        self, pattern: str, config: SearchConfig | None = None
    ) -> tuple[str, str] | None:
        """Validate AST pattern compilation up front before scanning any files."""
        if not self.is_available():
            return (
                "unavailable",
                "AstBackend is not available on this system. Requires ast-grep/tree-sitter.",
            )
        if config and getattr(config, "lang", None):
            try:
                lang = normalize_ast_language(config.lang)
            except ValueError:
                return ("invalid_input", f"Unsupported AST language {config.lang!r}.")
        else:
            lang = "python"
        try:
            parser = self._get_parser(lang)
        except RuntimeError:
            return (
                "unavailable",
                "AstBackend is not available on this system. Requires ast-grep/tree-sitter.",
            )
        try:
            self._get_query(parser, lang, pattern)
        except (ValueError, SyntaxError, TypeError) as exc:
            if self._is_simple_node_type_pattern(pattern):
                return (
                    "unavailable",
                    "Explicit AST search requires AST dependencies: the ast-grep wrapper backend "
                    "is required for this pattern.",
                )
            return ("invalid_input", f"Invalid AST pattern for language {lang!r}: {exc}")
        return None

    def _get_parsed_source_with_signature(
        self, parser: Any, file_path: str, lang: str
    ) -> tuple[FileSignature | None, bytes, list[str], Any]:
        cached = self._get_cached_parsed_source_entry_with_signature(file_path, lang)
        if cached is not None:
            return cached

        pre_sig = self._build_file_signature(file_path)
        fd_sig_matches = True
        with open(file_path, "rb") as f:
            source_bytes = f.read()
            content_sha256 = hashlib.sha256(source_bytes).hexdigest()
            try:
                fd_no = f.fileno()
            except (AttributeError, OSError, ValueError):
                fd_no = None
            if fd_no is not None:
                try:
                    fd_sig_matches = (
                        self._signature_from_stat(os.fstat(fd_no), content_sha256) == pre_sig
                    )
                except OSError:
                    fd_sig_matches = False
            else:
                fd_sig_matches = content_sha256 == pre_sig[5]

        tree = parser.parse(source_bytes)
        lines = _decode_source_lines(source_bytes)
        try:
            post_sig: FileSignature | None = self._build_file_signature(file_path)
        except OSError:
            post_sig = None

        if post_sig is not None and fd_sig_matches and pre_sig == post_sig:
            self._store_parsed_source_cache_entry(
                file_path,
                lang,
                post_sig,
                source_bytes,
                lines,
                tree,
            )
            return post_sig, source_bytes, lines, tree

        self._discard_cached_parsed_source((file_path, lang))
        return None, source_bytes, lines, tree

    def _get_parsed_source(
        self, parser: Any, file_path: str, lang: str
    ) -> tuple[bytes, list[str], Any]:
        _sig, source_bytes, lines, tree = self._get_parsed_source_with_signature(
            parser, file_path, lang
        )
        return source_bytes, lines, tree

    def _get_cached_lines(self, file_path: str, lang: str) -> list[str] | None:
        cached = self._get_cached_parsed_source_entry(file_path, lang)
        if cached is not None:
            return cached[1]
        return None

    def _load_lines_for_signature(
        self, file_path: str, lang: str, expected_signature: FileSignature
    ) -> list[str] | None:
        try:
            cached_entry = self._get_cached_parsed_source_entry_with_signature(file_path, lang)
        except OSError:
            return None
        if cached_entry is not None:
            return cached_entry[2] if cached_entry[0] == expected_signature else None
        try:
            with open(file_path, "rb") as f:
                raw_bytes = f.read()
                content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                fd_sig = self._signature_from_stat(os.fstat(f.fileno()), content_sha256)
            post_read_sig = self._build_file_signature(file_path)
        except OSError:
            return None
        return (
            _decode_source_lines(raw_bytes)
            if fd_sig == expected_signature and post_read_sig == expected_signature
            else None
        )

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        validate_max_count(config)
        if not self.is_available():
            # Backend Fail-Closed Contract (base.py): a real failure must raise
            # BackendExecutionError, never fall through to a silent-empty result.
            raise BackendExecutionError("AstBackend requires tree-sitter to be installed.")

        if config and (config.invert_match or config.word_regexp):
            # M8 audit: neither AST backend implements inverted (`-v`) / whole-word (`-w`)
            # MATCH semantics -- silently ignoring them returned the WRONG (non-inverted) match
            # set as if it were inverted. Fail closed: raise, never silently drop.
            raise BackendExecutionError(
                "invert-match (-v) / word-regexp (-w) are not supported for AST structural "
                "search; use plain `tg search` for inverted or whole-word matching."
            )

        lang = "python"
        if config and hasattr(config, "lang") and config.lang:
            lang = config.lang
        else:
            lang = _AST_EXTENSION_LANGUAGES.get(Path(file_path).suffix.lower(), "python")
        lang = normalize_ast_language(lang)

        persistent_cached_result = self._load_persistent_cached_result(
            file_path,
            lang,
            pattern,
            invert_match=bool(config.invert_match if config else False),
            word_regexp=bool(config.word_regexp if config else False),
        )
        if persistent_cached_result is not None:
            return self._cap_to_max_count(persistent_cached_result, config)

        if self._is_simple_node_type_pattern(pattern):
            index_sig = self._build_file_signature(file_path)
            node_type_index = self._load_persistent_node_type_index(
                file_path, lang, expected_signature=index_sig
            )
            if node_type_index is not None and pattern in node_type_index:
                lines = self._load_lines_for_signature(file_path, lang, index_sig)
                if lines is None:
                    self._node_type_index_cache.pop((file_path, lang), None)
                else:
                    result = self._build_matches_from_node_spans(
                        file_path,
                        lines,
                        node_type_index.get(pattern, []),
                        "ast_structural_index_cache",
                    )
                    if result.total_matches > 0:
                        self._persist_result_cache(
                            file_path,
                            lang,
                            pattern,
                            result,
                            invert_match=bool(config.invert_match if config else False),
                            word_regexp=bool(config.word_regexp if config else False),
                            source_signature=index_sig,
                        )
                        return self._cap_to_max_count(result, config)

        parser = self._get_parser(lang)
        source_sig, _source_bytes, lines, tree = self._get_parsed_source_with_signature(
            parser, file_path, lang
        )
        if self._is_simple_node_type_pattern(pattern):
            node_type_index = self._build_node_type_index(tree.root_node)
            if source_sig is not None:
                self._persist_node_type_index(
                    file_path,
                    lang,
                    node_type_index,
                    source_signature=source_sig,
                )
            result = self._build_matches_from_node_spans(
                file_path,
                lines,
                node_type_index.get(pattern, []),
                "ast_structural_index",
            )
            if result.total_matches > 0:
                if source_sig is not None:
                    self._persist_result_cache(
                        file_path,
                        lang,
                        pattern,
                        result,
                        invert_match=bool(config.invert_match if config else False),
                        word_regexp=bool(config.word_regexp if config else False),
                        source_signature=source_sig,
                    )
                return self._cap_to_max_count(result, config)

        try:
            query = self._get_query(parser, lang, pattern)
        except Exception as exc:
            # Audit MED: a broad `except Exception` here converted a malformed/misspelled AST
            # node-type pattern into a look-alike 0-match result with zero logging — a
            # silent false negative (sibling of the SILENT-FALLBACK class). Raise per base.py's
            # contract so run_command's except-BackendExecutionError handler reports a real
            # "invalid pattern" error instead of "0 matches".
            #
            # #144 hotfix / #141 DSL divergence: a bare identifier (e.g. "calculateTotal") that
            # already failed the node-type-index lookup above and then fails to compile as a
            # tree-sitter QUERY is not a malformed query -- it is an ast-grep-DSL code pattern
            # (tg run --pattern's native surface), which only AstGrepWrapperBackend speaks. The
            # native tree-sitter backend and the ast-grep wrapper are two different pattern DSLs;
            # when the wrapper is unavailable (e.g. CI without the ast-grep binary) routing falls
            # through to this native backend, which cannot serve that pattern. Fail closed with
            # the documented ast-grep-dependency message (matches agent_readiness.py's
            # skip_error_patterns) instead of the generic "invalid pattern" message, so an
            # environment gap is not misclassified as a real query bug. A non-simple pattern
            # (e.g. a malformed "(...)" query) keeps the original message unchanged.
            if self._is_simple_node_type_pattern(pattern):
                raise BackendExecutionError(
                    "Explicit AST search requires AST dependencies: the ast-grep wrapper "
                    f"backend is required for pattern {pattern!r} (the native tree-sitter "
                    "backend only serves structural node-type and (s-expression) queries, "
                    "not ast-grep code patterns)."
                ) from exc
            raise BackendExecutionError(
                f"AST query compilation failed (invalid pattern for language {lang!r}?): {exc}"
            ) from exc

        matches = []
        # M16 F2: dedupe by NODE SPAN, not line — two distinct same-line nodes
        # are two matches; only the EXACT same node (same span, e.g. a capture
        # seen twice) is suppressed.
        seen_spans: set[tuple[int, int]] = set()

        # We perform actual structural matching using tree-sitter queries instead of naive hash
        # to fix the ast matching accuracy issue
        if hasattr(query, "captures"):
            captures = query.captures(tree.root_node)
        else:
            import tree_sitter

            cursor = tree_sitter.QueryCursor(query)
            captures = cursor.captures(tree.root_node)

        if isinstance(captures, dict):
            capture_nodes = []
            for nodes in captures.values():
                capture_nodes.extend(nodes)
            iter_nodes = ((node, None) for node in capture_nodes)
        else:
            iter_nodes = captures

        for node, _ in iter_nodes:
            line_num = node.start_point[0] + 1
            start_byte = getattr(node, "start_byte", None)
            end_byte = getattr(node, "end_byte", None)
            if start_byte is None or end_byte is None:
                # Span-less node (synthetic fixture): dedupe per line.
                span: tuple[int, int] = (line_num, -1)
            else:
                span = (start_byte, end_byte)
            if span not in seen_spans and line_num <= len(lines):
                seen_spans.add(span)
                matches.append(
                    MatchLine(
                        line_number=line_num,
                        text=lines[line_num - 1],
                        file=file_path,
                        # M16 F1: byte span of the matched node so composite-rule
                        # accounting can dedupe by NODE SPAN, not line.
                        start_byte=start_byte,
                        end_byte=end_byte,
                        citation_matched=True,
                    )
                )

        logger.debug("AST search completed for %s with %d matches", file_path, len(matches))

        matches.sort(key=lambda m: (m.line_number, m.start_byte or 0))

        result = SearchResult(
            matches=matches,
            total_files=1 if matches else 0,
            total_matches=len(matches),
            routing_backend="AstBackend",
            routing_reason="ast_structural_match",
            routing_distributed=False,
            routing_worker_count=1,
        )
        if source_sig is not None:
            self._persist_result_cache(
                file_path,
                lang,
                pattern,
                result,
                invert_match=bool(config.invert_match if config else False),
                word_regexp=bool(config.word_regexp if config else False),
                source_signature=source_sig,
            )
        return self._cap_to_max_count(result, config)
