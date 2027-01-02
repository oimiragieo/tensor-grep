from __future__ import annotations

import os
import re
from collections import OrderedDict
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlparse

from lsprotocol.converters import get_converter
from lsprotocol.types import (
    INITIALIZE,
    TEXT_DOCUMENT_DEFINITION,
    TEXT_DOCUMENT_DID_CHANGE,
    TEXT_DOCUMENT_DID_CLOSE,
    TEXT_DOCUMENT_DID_OPEN,
    TEXT_DOCUMENT_DID_SAVE,
    TEXT_DOCUMENT_DOCUMENT_SYMBOL,
    TEXT_DOCUMENT_PREPARE_RENAME,
    TEXT_DOCUMENT_REFERENCES,
    TEXT_DOCUMENT_RENAME,
    WORKSPACE_SYMBOL,
    DefinitionParams,
    DidChangeTextDocumentParams,
    DidCloseTextDocumentParams,
    DidOpenTextDocumentParams,
    DidSaveTextDocumentParams,
    DocumentSymbol,
    DocumentSymbolParams,
    InitializeParams,
    Location,
    OptionalVersionedTextDocumentIdentifier,
    Position,
    PrepareRenameDefaultBehavior,
    PrepareRenameParams,
    PrepareRenamePlaceholder,
    Range,
    ReferenceParams,
    RenameParams,
    SymbolInformation,
    SymbolKind,
    TextDocumentEdit,
    TextEdit,
    WorkspaceEdit,
    WorkspaceSymbolParams,
)
from pygls.lsp.server import LanguageServer

from tensor_grep.cli import lsp_rename_spans, lsp_repo_root, lsp_symbol_ranges, repo_map
from tensor_grep.cli.lsp_external_provider import ExternalLSPProviderManager, LSPTransportError
from tensor_grep.cli.lsp_position_encoding import (
    _LSP_EOL_RE as _LSP_EOL_RE,
)
from tensor_grep.cli.lsp_position_encoding import (
    SUPPORTED_POSITION_ENCODINGS,
    build_native_reference_locations,
    collect_native_workspace_symbols,
    dedupe_symbol_informations,
    document_symbols_from_external_payload,
    location_key,
    locations_from_external_payload,
    make_confined_resource_loaders,
    provider_position_encoding,
    resolve_initialized_workspace_paths,
    resolve_initialized_workspace_roots,
    resolve_initialized_workspace_uris,
    translate_position,
    translate_prepare_rename_result,
    translate_workspace_edit,
    workspace_symbols_from_external_payload,
)
from tensor_grep.cli.lsp_position_encoding import (
    _codepoint_col_to_utf8 as _codepoint_col_to_utf8,
)
from tensor_grep.cli.lsp_position_encoding import (
    _codepoint_col_to_utf16 as _codepoint_col_to_utf16,
)
from tensor_grep.cli.lsp_position_encoding import (
    _utf8_col_to_codepoint as _utf8_col_to_codepoint,
)
from tensor_grep.cli.lsp_position_encoding import (
    _utf16_col_to_codepoint as _utf16_col_to_codepoint,
)
from tensor_grep.cli.lsp_position_encoding import (
    codepoint_to_col as _encoding_codepoint_to_col,
)
from tensor_grep.cli.lsp_position_encoding import (
    col_to_codepoint as _encoding_col_to_codepoint,
)
from tensor_grep.cli.lsp_position_encoding import (
    position_to_offset as _encoding_position_to_offset,
)
from tensor_grep.cli.lsp_position_encoding import (
    split_lsp_lines as split_lsp_lines,
)
from tensor_grep.cli.lsp_provider_setup import canonical_language, supported_lsp_languages
from tensor_grep.cli.lsp_rename_spans import ConfinedDocument, NativeRenamePlan
from tensor_grep.cli.navigation.lsp_provider import _provider_language_for_path
from tensor_grep.io.trusted_paths import resolve_named

# audit I3: max entries per LRU cache dict.
_DOCUMENTS_CACHE_MAX = 512
_REPO_MAP_CACHE_MAX = 64


class TensorGrepLSPServer(LanguageServer):  # type: ignore
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # audit I3: use OrderedDict-backed LRU caches so that open documents and
        # repo maps cannot grow without bound.  Eviction is LRU (move_to_end on
        # access, popitem(last=False) when over limit).
        self.open_documents: dict[str, str] = {}
        self.document_languages: dict[str, str] = {}
        self.documents_cache: OrderedDict[str, str] = OrderedDict()
        self.repo_map_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.workspace_root_uris: list[str] = []
        self._client_sends_folders = False
        self.provider_mode = "native"
        self.external_providers = ExternalLSPProviderManager()
        # audit B13: position encoding negotiated with the client, mirrored from
        # pygls' own ``ls.workspace.position_encoding`` once INITIALIZE runs (see
        # the ``initialize`` feature handler + ``_negotiate_position_encoding``
        # below). "utf-16" is the LSP default and stays in effect until then.
        self._position_encoding: str = "utf-16"


server = TensorGrepLSPServer("tensor-grep-lsp", "v0.3.0")


_WINDOWS_DRIVE_SCHEME_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_URI_SCHEME_TOKEN_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _uri_scheme(uri: str) -> str | None:
    """Return the lowercased URI scheme of *uri*, or None if it is not URI-shaped.

    URI-shaped: starts with a scheme token (``[a-zA-Z][a-zA-Z0-9+.-]*:``) that is NOT a
    Windows drive prefix (``C:\\...`` / ``c:/...`` — a single-letter colon form). So
    ``file:/C:/x`` and ``file:///C:/x`` are URIs while ``C:/x`` and ``C:\\x`` stay bare
    local paths (audit-M3 gate finding 3). ``untitled:`` and other non-file schemes ARE
    scheme-shaped and are refused by ``_uri_to_path`` (fail closed).
    """
    if _WINDOWS_DRIVE_SCHEME_RE.match(uri):
        return None
    if _URI_SCHEME_TOKEN_RE.match(uri):
        return urlparse(uri).scheme.lower()
    return None


def _uri_to_path(uri: str, *, resolve: bool = True) -> Path:
    """Resolve a URI — or a bare local path handed in by an in-process caller — to a Path.

    Only URI-shaped strings (a ``scheme:`` token that is not a Windows drive prefix) are
    URI-parsed, and the scheme is matched case-insensitively — ``file://`` and ``FILE://`` are
    both valid file targets. Any NON-file scheme (``http://``, ``ftp://``, ``untitled:``,
    unknown schemes) raises ``ValueError`` fail-closed instead of being silently resolved as a
    relative filesystem path: an ``http://`` string previously resolved relative to the process
    CWD and could land INSIDE the workspace root, so the confinement check compared the wrong
    thing (audit-M3 gate finding 1). All RFC-8089 ``file:`` forms parse to a local Path
    (``file:///``, single-slash ``file:/``, ``file:``, and UNC ``file://host/share``) — the
    single-slash form previously fell through to drive-relative path resolution and could
    escape the root (gate finding 3). Bare relative/absolute local paths (no scheme token,
    e.g. ``C:\\...``, ``c:/...``, ``repo/mod.py``) keep their path semantics for the
    in-process callers that pass paths.
    """
    if _uri_scheme(uri) is not None:
        parsed = urlparse(uri)
        if parsed.scheme.lower() != "file":
            raise ValueError(f"non-file URI scheme {parsed.scheme!r} is not a confined edit target")
        path = unquote(parsed.path)
        if parsed.netloc:
            path = f"//{parsed.netloc}{path}"
        # Drive-absolute strip, WINDOWS ONLY: ``/C:/...`` is a Windows drive-absolute path
        # (``file:/C:/Windows/evil`` -> ``C:\Windows\evil``). On POSIX that leading ``/`` is
        # ROOT-ANCHORED and must stay — stripping it produces a RELATIVE path (``C:/Windows/
        # evil``) that resolves inside the process CWD, recreating the drive-relative escape
        # the contract forbids (caught on Linux CI by test_uri_to_path_handles_single_slash_
        # file_uri: `assert True is False`).
        if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return resolve_named(path) if resolve else Path(path)
    expanded = Path(uri).expanduser()
    return resolve_named(expanded) if resolve else expanded


def _path_to_uri(path: str | Path) -> str:
    return Path(path).resolve().as_uri()


def _valid_external_document_uri(uri: object) -> bool:
    """Whether a provider-supplied target is a syntactically valid ABSOLUTE ``file:`` URI.

    External (untrusted) WorkspaceEdit targets must be full ``file:`` DocumentUris — never
    bare paths or server-local forms — because the original string is FORWARDED UNCHANGED
    to the LSP client, so the path proven safe here must be exactly the path the client
    applies (audit-M3 gate round-3 HIGH: path-rootless/malformed forms such as ``file:C:evil``,
    ``file:relative.py``, `` file:///C:/x`` or ``+file://...`` resolved against the server's
    per-drive CWD and PASSED as in-root). Rejects:

    - non-string values,
    - leading/trailing whitespace (a DocumentUri never starts/ends with a space),
    - a non-``file`` scheme (and Windows-drive bare paths, which are not URIs at all),
    - decoded control characters in the path (``%00`` NUL and friends),
    - path-rootless forms: after stripping the scheme the path component must be absolute
      (``/``-leading, an UNC share path under a netloc, or a drive-absolute ``C:/...`` form).

    Trusted in-process bare-path callers do NOT go through this validator — only external
    provider responses do (``_workspace_edit_refused`` / ``_document_change_member_targets``).
    """
    if not isinstance(uri, str):
        return False
    if uri != uri.strip():
        return False
    if _WINDOWS_DRIVE_SCHEME_RE.match(uri) or not _URI_SCHEME_TOKEN_RE.match(uri):
        return False
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "file":
        return False
    decoded_path = unquote(parsed.path)
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in decoded_path):
        return False
    if parsed.netloc:
        return parsed.path.startswith("/")
    return parsed.path.startswith("/") or bool(_WINDOWS_DRIVE_SCHEME_RE.match(parsed.path))


def _resolve_repo_root(path: Path, ls: Any = None) -> Path:
    return lsp_repo_root.locate(path, ls, _uri_to_path)[0]


def _path_within_root(path: str | Path, root: Path) -> bool:
    """Whether ``path`` resolves inside (or is) ``root`` — used to confine LSP edits."""
    try:
        target = Path(path).resolve()
    except (OSError, ValueError):
        return False
    root_resolved = root.resolve()
    return target == root_resolved or root_resolved in target.parents


def _uri_within_root(uri: str, root: Path) -> bool:
    try:
        return _path_within_root(_uri_to_path(uri), root)
    except (OSError, ValueError):
        return False


_LSP_FILE_OP_KINDS = frozenset({"create", "rename", "delete"})


def _document_change_member_targets(entry: object) -> tuple[list[str], bool]:
    """Classify ONE ``documentChanges`` member as exactly one recognized shape.

    Returns ``(target_uris, opaque)``: a text edit (``kind`` absent, ``textDocument.uri`` a
    non-empty string) or a file-op (``kind`` create/delete with a non-empty string ``uri``, or
    rename with non-empty string ``oldUri``+``newUri``). EVERYTHING else is opaque — both shapes
    at once (a hybrid member), neither, an unknown ``kind``, wrong value types — and cannot be
    proven within-root, so the whole edit must be refused (A53 no-weaker-fallback; audit-M3 gate
    finding 2).
    """
    if not isinstance(entry, dict):
        return [], True
    kind = entry.get("kind")
    if "kind" not in entry:
        # Text-edit shape: the kind key must be ABSENT. A present-but-null ``"kind": null``
        # is an opaque member, not a text edit (gate finding 2a).
        text_document = entry.get("textDocument")
        if isinstance(text_document, dict):
            uri = text_document.get("uri")
            if isinstance(uri, str) and uri and _valid_external_document_uri(uri):
                return [uri], False
        return [], True
    # A file-op member carrying a textDocument key is a hybrid: neither shape alone, refuse.
    if "textDocument" in entry:
        return [], True
    if kind == "rename":
        old_uri = entry.get("oldUri")
        new_uri = entry.get("newUri")
        if (
            isinstance(old_uri, str)
            and old_uri
            and _valid_external_document_uri(old_uri)
            and isinstance(new_uri, str)
            and new_uri
            and _valid_external_document_uri(new_uri)
        ):
            return [old_uri, new_uri], False
        return [], True
    if kind in _LSP_FILE_OP_KINDS:  # create / delete
        uri = entry.get("uri")
        if isinstance(uri, str) and uri and _valid_external_document_uri(uri):
            return [uri], False
        return [], True
    return [], True


def _workspace_edit_target_uris(result: dict[str, Any]) -> list[str]:
    """Collect every edited document URI from an external provider's WorkspaceEdit response
    (the ``changes`` map AND every recognized ``documentChanges`` shape — text edits plus the
    CreateFile / RenameFile / DeleteFile file-operation members) so they can be confined.

    Audit M3: the file-op members carry no ``textDocument`` key, so they were previously
    invisible and a file-op-only edit collected zero URIs — the enforcement guard then
    passed vacuously and out-of-root file-ops were not confined.

    Relay residual (relay-only TOCTOU): tg resolves each target here at relay time while the
    IDE applies the edit later, so a filesystem swap between check and apply is an inherent
    relay-only TOCTOU (tg never opens the file). ``_path_within_root`` canonicalizes
    junctions/case/8.3 aliases at CHECK time, so the alias-escape class is covered there;
    confinement is NOT an opened-identity guarantee.
    """
    uris: list[str] = []
    changes = result.get("changes")
    if isinstance(changes, dict):
        uris.extend(str(key) for key in changes)
    document_changes = result.get("documentChanges")
    if isinstance(document_changes, list):
        for entry in document_changes:
            targets, _opaque = _document_change_member_targets(entry)
            uris.extend(targets)
    return uris


def _workspace_edit_has_opaque_member(result: dict[str, Any]) -> bool:
    """Whether a WorkspaceEdit has a ``documentChanges`` value tg cannot confine.

    Fail closed (A53 no-weaker-fallback): a present ``document_changes`` (snake_case) key in a
    RAW provider response is opaque — the confinement paths read only the wire form
    ``documentChanges``, so its value can never be enumerated, yet ``WorkspaceEdit(**result)``
    accepts that field name and serializes it outbound (gate finding 2b); a
    present-but-non-list ``documentChanges`` value can never be enumerated either (gate
    finding 2); and any member that is not EXACTLY one recognized shape — text edit,
    CreateFile, RenameFile, DeleteFile — cannot be proven within-root. In every such case the
    whole edit is refused rather than passed through an empty confinement guarantee.
    """
    if "document_changes" in result:
        return True
    document_changes = result.get("documentChanges")
    if document_changes is None:
        return False
    if not isinstance(document_changes, list):
        return True
    return any(
        opaque
        for _, opaque in (_document_change_member_targets(entry) for entry in document_changes)
    )


def _workspace_edit_refused(result: dict[str, Any], workspace_root: Path) -> bool:
    """Fail-closed confinement decision for an external provider WorkspaceEdit.

    Returns True (refuse the WHOLE edit) if any collected target is not a syntactically valid
    absolute ``file:`` URI (gate round-3 HIGH: path-rootless/malformed forms such as
    ``file:C:evil`` or `` file:///C:/x`` resolve against the server's per-drive CWD and pass as
    in-root, yet the ORIGINAL string is forwarded unchanged), OR resolves outside
    ``workspace_root``, OR any ``documentChanges`` member is opaque (unrecognized shape /
    missing required URI) — i.e. it cannot be proven within-root. Replaces the old vacuous
    ``if edit_uris and all(...)`` guard, which collected nothing for the file-op shape and so
    passed silently: an empty guarantee that read as a check.
    """
    if _workspace_edit_has_opaque_member(result):
        return True
    for uri in _workspace_edit_target_uris(result):
        if not _valid_external_document_uri(uri):
            return True
        if not _uri_within_root(uri, workspace_root):
            return True
    return False


def _invalidate_repo_map_cache(ls: TensorGrepLSPServer, uri: str) -> None:
    try:
        repo_root = _resolve_repo_root(_uri_to_path(uri), ls)
    except Exception:
        return
    ls.repo_map_cache.pop(str(repo_root), None)


def _lru_put(od: OrderedDict[str, Any], key: str, value: Any, max_size: int) -> None:
    """Insert/update *key* in the LRU OrderedDict, evicting the oldest entry if needed."""
    od.pop(key, None)
    od[key] = value
    while len(od) > max_size:
        od.popitem(last=False)


def _lru_get(od: OrderedDict[str, Any], key: str) -> Any | None:
    """Return the value for *key* and promote it to MRU position, or None."""
    value = od.pop(key, None)
    if value is None:
        return None
    od[key] = value
    return value


def _get_repo_map_for_root(ls: TensorGrepLSPServer, repo_root: Path) -> dict[str, Any]:
    cache_key = str(repo_root)
    cached = _lru_get(ls.repo_map_cache, cache_key)
    if cached is not None:
        return cast(dict[str, Any], cached)
    current = repo_map.build_repo_map(repo_root)
    _lru_put(ls.repo_map_cache, cache_key, current, _REPO_MAP_CACHE_MAX)
    return current


def _get_repo_map(ls: TensorGrepLSPServer, uri: str) -> dict[str, Any]:
    root = lsp_repo_root.answer_root(_uri_to_path(uri), ls, _uri_to_path)
    return _get_repo_map_for_root(ls, root)


def _external_client_for_uri(
    ls: TensorGrepLSPServer,
    uri: str,
    *,
    deadline_monotonic: float | None = None,
) -> Any | None:
    client_language_id = ls.document_languages.get(uri)
    language = _infer_language(uri, client_language_id=client_language_id)
    if language is None:
        return None
    workspace_root = _resolve_repo_root(_uri_to_path(uri), ls)
    ensure_language_id = client_language_id or language
    try:
        client = ls.external_providers.get_client(language=language, workspace_root=workspace_root)
        deadline = (
            deadline_monotonic
            if deadline_monotonic is not None
            else repo_map._lsp_operation_deadline()
        )
        repo_map._run_lsp_with_operation_budget(
            client,
            deadline,
            lambda: client.ensure_document(
                uri=uri, text=_document_text(ls, uri), language_id=ensure_language_id
            ),
        )
        return client
    except (FileNotFoundError, LSPTransportError, ValueError):
        return None


def _canonical_document_uri_key(uri: str) -> str:
    try:
        raw_path = _uri_to_path(uri, resolve=False)
        canonical = (
            raw_path.parent.resolve() / raw_path.name if raw_path.name else raw_path.resolve()
        )
        return f"file:{os.path.normcase(os.path.normpath(str(canonical)))}"
    except (OSError, ValueError):
        return uri


def _workspace_text_documents(ls: TensorGrepLSPServer) -> dict[str, Any]:
    try:
        workspace = ls.workspace
    except RuntimeError:
        return {}
    text_docs = getattr(workspace, "text_documents", None)
    return text_docs if isinstance(text_docs, dict) else {}


def _live_open_document_text(ls: TensorGrepLSPServer, uri: str) -> str | None:
    if uri in ls.open_documents:
        return ls.open_documents[uri]
    doc = _workspace_text_documents(ls).get(uri)
    source = getattr(doc, "source", None) if doc is not None else None
    return source if isinstance(source, str) else None


def _live_open_buffers(ls: TensorGrepLSPServer) -> dict[str, str]:
    merged: dict[str, str] = {}
    for doc_uri, doc in _workspace_text_documents(ls).items():
        source = getattr(doc, "source", None)
        if isinstance(source, str):
            merged[doc_uri] = source
    merged.update(ls.open_documents)
    return merged


def _document_text(ls: TensorGrepLSPServer, uri: str) -> str:
    live = _live_open_document_text(ls, uri)
    if live is not None:
        return live
    # audit I3: promote to MRU on each access for reloadable disk cache.
    cached = _lru_get(ls.documents_cache, uri)
    if cached is not None:
        return cast(str, cached)
    path = _uri_to_path(uri)
    if path.exists():
        text = path.read_text(encoding="utf-8")
        _lru_put(ls.documents_cache, uri, text, _DOCUMENTS_CACHE_MAX)
        return text
    return ""


_SUPPORTED_LSP_LANGUAGES = frozenset(supported_lsp_languages())
_CLIENT_LANGUAGE_ALIASES = {
    "typescriptreact": "typescript",
    "javascriptreact": "javascript",
}


def _infer_language(uri: str, *, client_language_id: str | None = None) -> str | None:
    try:
        inferred = _provider_language_for_path(_uri_to_path(uri, resolve=False))
    except (OSError, ValueError):
        inferred = None
    if inferred is not None:
        return inferred
    if client_language_id:
        normalized = client_language_id.strip().lower()
        mapped = _CLIENT_LANGUAGE_ALIASES.get(normalized) or canonical_language(normalized)
        if mapped in _SUPPORTED_LSP_LANGUAGES:
            return mapped
    return None


# audit B13: thin wrappers delegating position encoding conversions.
def _to_cp_col(ls: TensorGrepLSPServer, line_text: str, col: int) -> int:
    """Convert *col* from the client's position encoding to a codepoint index."""
    return _encoding_col_to_codepoint(ls._position_encoding, line_text, col)


def _from_cp_col(ls: TensorGrepLSPServer, line_text: str, cp_col: int) -> int:
    """Convert a codepoint column index to the client's position encoding."""
    return _encoding_codepoint_to_col(ls._position_encoding, line_text, cp_col)


def _word_cp_span_at_position(
    text: str,
    position: Position,
    ls: TensorGrepLSPServer | None = None,
) -> tuple[str, int, tuple[int, int]] | None:
    # audit B13: convert incoming wire column to codepoint offset before indexing.
    lines = split_lsp_lines(text)
    if position.line < 0 or position.line >= len(lines):
        return None
    line = lines[position.line]
    if not line:
        return None
    raw_col = int(position.character)
    character = _to_cp_col(ls, line, raw_col) if ls is not None else raw_col
    character = max(0, min(character, len(line)))
    start, end = character, character

    if start == len(line) and start > 0:
        start -= 1
        end = start + 1
    elif start < len(line) and not (line[start].isalnum() or line[start] in "_$") and start > 0:
        start -= 1
        end = start + 1
    elif end < len(line):
        end += 1

    if start < 0 or start >= len(line) or not (line[start].isalnum() or line[start] in "_$"):
        return None
    while start > 0 and (line[start - 1].isalnum() or line[start - 1] in "_$"):
        start -= 1
    while end < len(line) and (line[end].isalnum() or line[end] in "_$"):
        end += 1
    symbol = line[start:end]
    return (symbol, position.line, (start, end)) if symbol else None


def _word_range_at_position(
    text: str,
    position: Position,
    ls: TensorGrepLSPServer | None = None,
) -> tuple[str, Range] | None:
    resolved = _word_cp_span_at_position(text, position, ls)
    if resolved is None:
        return None
    symbol, line_no, (start, end) = resolved
    line = split_lsp_lines(text)[line_no]
    # audit B13: convert codepoint columns back to the client encoding.
    wire_start = _from_cp_col(ls, line, start) if ls is not None else start
    wire_end = _from_cp_col(ls, line, end) if ls is not None else end
    return (
        symbol,
        Range(
            start=Position(line=line_no, character=wire_start),
            end=Position(line=line_no, character=wire_end),
        ),
    )


def _kind_to_symbol_kind(kind: str) -> SymbolKind:
    normalized = kind.lower()
    if normalized == "class":
        return SymbolKind.Class
    if normalized in {"function", "method"}:
        return SymbolKind.Function
    if normalized in {"constant", "const"}:
        return SymbolKind.Constant
    if normalized in {"module", "namespace"}:
        return SymbolKind.Namespace
    if normalized in {"interface", "trait"}:
        return SymbolKind.Interface
    if normalized == "struct":
        return SymbolKind.Struct
    if normalized == "enum":
        return SymbolKind.Enum
    if normalized in {"variable", "field"}:
        return SymbolKind.Variable
    return SymbolKind.Object


def _line_rename_edits(
    ls: TensorGrepLSPServer,
    line_no: int,
    line_text: str,
    columns: list[tuple[int, int]],
    new_name: str,
    seen_ranges: set[tuple[int, int, int, int]],
) -> list[TextEdit]:
    edits: list[TextEdit] = []
    for start_cp, end_cp in columns:
        start_col = _from_cp_col(ls, line_text, start_cp)
        end_col = _from_cp_col(ls, line_text, end_cp)
        current_range = (line_no, start_col, line_no, end_col)
        if current_range in seen_ranges:
            continue
        seen_ranges.add(current_range)
        pos_start = Position(line=line_no, character=start_col)
        pos_end = Position(line=line_no, character=end_col)
        edits.append(TextEdit(range=Range(start=pos_start, end=pos_end), new_text=new_name))
    return edits


def _location_from_entry(entry: dict[str, Any]) -> Location:
    """Build a Location from a repo-map entry with multiline end-column clamping."""
    return lsp_symbol_ranges.clamp_location_from_entry(
        entry, text=None, encoding="utf-16", path_to_uri=_path_to_uri
    )


def _external_confined_resource_loaders(
    ls: TensorGrepLSPServer,
    workspace_root: Path | None,
    open_buffers: dict[str, ConfinedDocument] | None = None,
) -> tuple[Callable[[str], str | None], Callable[[str], str]]:
    return make_confined_resource_loaders(
        direct_text=lambda u: _live_open_document_text(ls, u),
        uri_to_path=partial(_uri_to_path, resolve=False),
        workspace_root=workspace_root,
        open_buffers=open_buffers,
        merged_buffers=lambda: list(_live_open_buffers(ls).items()),
        collect_buffers=lsp_rename_spans.collect_open_buffers,
        within_root=_path_within_root,
        read_confined=lsp_rename_spans.read_confined_document,
    )


def _external_document_text_loader(
    ls: TensorGrepLSPServer,
    workspace_root: Path | None,
    open_buffers: dict[str, ConfinedDocument] | None = None,
) -> Callable[[str], str | None]:
    return _external_confined_resource_loaders(ls, workspace_root, open_buffers)[0]


def _run_external_lsp_operation(
    client: Any,
    operation: Callable[[], Any],
    *,
    deadline_monotonic: float | None = None,
) -> Any:
    return repo_map._run_lsp_with_operation_budget(
        client,
        deadline_monotonic
        if deadline_monotonic is not None
        else repo_map._lsp_operation_deadline(),
        operation,
    )


def _document_symbols_for_uri(
    ls: TensorGrepLSPServer, uri: str
) -> list[DocumentSymbol | SymbolInformation]:
    """Return external or native document symbols for *uri*."""
    if ls.provider_mode != "native":
        deadline_monotonic = repo_map._lsp_operation_deadline()
        client = _external_client_for_uri(ls, uri, deadline_monotonic=deadline_monotonic)
        if client is not None:
            provider_enc = provider_position_encoding(client)
            dst_encoding = ls._position_encoding
            if provider_enc is None or dst_encoding not in SUPPORTED_POSITION_ENCODINGS:
                if ls.provider_mode == "lsp":
                    return []
            else:
                try:
                    external_result = _run_external_lsp_operation(
                        client,
                        lambda: client.request(
                            "textDocument/documentSymbol", {"textDocument": {"uri": uri}}
                        ),
                        deadline_monotonic=deadline_monotonic,
                    )
                except LSPTransportError:
                    external_result = None
                else:
                    load_text = _external_document_text_loader(ls, _resolve_workspace_root(ls, uri))
                    external_symbols = document_symbols_from_external_payload(
                        external_result,
                        uri=uri,
                        src_encoding=provider_enc,
                        dst_encoding=dst_encoding,
                        load_text=load_text,
                    )
                    if external_symbols is None:
                        if ls.provider_mode == "lsp":
                            return []
                    elif external_symbols:
                        return external_symbols
    path = _uri_to_path(uri)
    current_repo_map = _get_repo_map(ls, uri)
    symbols = [
        dict(current)
        for current in current_repo_map.get("symbols", [])
        if str(Path(str(current.get("file", ""))).resolve()) == str(path)
    ]
    symbols.sort(key=lambda item: (int(item.get("line", 0)), str(item.get("name", ""))))
    doc_text = _safe_document_text(ls, uri)
    spans = lsp_symbol_ranges.collect_document_symbol_ast_spans(doc_text, str(path), symbols)
    native_symbols: list[DocumentSymbol | SymbolInformation] = []
    for current in symbols:
        full_range, selection_range = lsp_symbol_ranges.document_symbol_ranges(
            current,
            text=doc_text,
            encoding=ls._position_encoding,
            path_to_uri=_path_to_uri,
            ast_spans=lsp_symbol_ranges.document_symbol_ast_spans(spans, current),
        )
        native_symbols.append(
            DocumentSymbol(
                name=str(current.get("name", "")),
                kind=_kind_to_symbol_kind(str(current.get("kind", "symbol"))),
                range=full_range,
                selection_range=selection_range,
                detail=str(current.get("kind", "")) or None,
                children=None,
            )
        )
    return native_symbols


def _resolve_workspace_root(ls: TensorGrepLSPServer, path_hint: str | None) -> Path | None:
    """Resolve the workspace root independently of open documents (audit B16).

    Resolution order:
    1. Explicit *path_hint* URI (most specific — used by the handler when available).
    2. Any initialized workspace URI/folder/root on *ls*.
    3. Any live open buffer, then any document in the cache.
    4. Current working directory (last resort — avoids returning None when no
       documents are open, which blocked workspace/symbol before this fix).
    """
    if path_hint:
        try:
            return _resolve_repo_root(_uri_to_path(path_hint), ls)
        except Exception:
            pass
    for ws_uri in resolve_initialized_workspace_uris(ls):
        try:
            return _resolve_repo_root(_uri_to_path(ws_uri), ls)
        except (OSError, ValueError):
            pass
    for first_uri in (*_live_open_buffers(ls), *reversed(ls.documents_cache)):
        try:
            return _resolve_repo_root(_uri_to_path(first_uri), ls)
        except Exception:
            pass
    # audit B16: fall back to cwd so workspace/symbol works before any doc is open.
    try:
        return _resolve_repo_root(Path.cwd(), ls)
    except Exception:
        return None


def _workspace_symbols(
    ls: TensorGrepLSPServer,
    query: str,
    path_hint: str | None = None,
    *,
    roots: list[Path] | None = None,
) -> list[SymbolInformation]:
    # audit B16: resolve workspace root independently of open docs.
    if roots is not None:
        target_roots = list(roots)
    else:
        fallback = _resolve_workspace_root(ls, path_hint)
        target_roots = [fallback] if fallback is not None else []
    if not target_roots:
        return []
    combined: list[SymbolInformation] = []
    if ls.provider_mode == "native":
        native_fallback_roots = target_roots
    else:
        deadline_monotonic = repo_map._lsp_operation_deadline()
        live_uris = list(_live_open_buffers(ls))
        native_fallback_roots = []
        for root in target_roots:
            effective_hint = (
                path_hint
                if roots is None and path_hint is not None
                else next((u for u in live_uris if _uri_within_root(u, root)), None)
                or root.as_uri()
            )
            client = _external_client_for_uri(
                ls, effective_hint, deadline_monotonic=deadline_monotonic
            )
            if client is None:
                native_fallback_roots.append(root)
                continue
            provider_enc = provider_position_encoding(client)
            dst_encoding = ls._position_encoding
            if provider_enc is None or dst_encoding not in SUPPORTED_POSITION_ENCODINGS:
                if ls.provider_mode == "lsp":
                    return []
                native_fallback_roots.append(root)
                continue
            try:
                result = _run_external_lsp_operation(
                    client,
                    partial(client.request, "workspace/symbol", {"query": query}),
                    deadline_monotonic=deadline_monotonic,
                )
            except LSPTransportError:
                native_fallback_roots.append(root)
                continue
            external_symbols = workspace_symbols_from_external_payload(
                result,
                src_encoding=provider_enc,
                dst_encoding=dst_encoding,
                load_text=_external_document_text_loader(ls, root),
            )
            if external_symbols is None:
                if ls.provider_mode == "lsp":
                    return []
                native_fallback_roots.append(root)
            elif external_symbols:
                combined.extend(external_symbols)
            else:
                native_fallback_roots.append(root)
    if native_fallback_roots:
        combined.extend(
            collect_native_workspace_symbols(
                native_fallback_roots,
                query,
                get_repo_map=partial(_get_repo_map_for_root, ls),
                kind_to_symbol_kind=_kind_to_symbol_kind,
                location_from_entry=_location_from_entry,
            )
        )
    return dedupe_symbol_informations(combined)


def _external_locations_for_position(
    ls: TensorGrepLSPServer,
    uri: str,
    text: str,
    position: Position,
    method: str,
    native_locations: list[Location],
    *,
    extra_params: dict[str, Any] | None = None,
) -> list[Location]:
    if ls.provider_mode == "native":
        return native_locations
    deadline_monotonic = repo_map._lsp_operation_deadline()
    client = _external_client_for_uri(ls, uri, deadline_monotonic=deadline_monotonic)
    if client is None:
        return native_locations
    provider_enc = provider_position_encoding(client)
    dst_encoding = ls._position_encoding
    outgoing_pos = (
        translate_position(
            text,
            position.line,
            position.character,
            src_encoding=dst_encoding,
            dst_encoding=provider_enc,
        )
        if provider_enc is not None
        else None
    )
    if provider_enc is None or outgoing_pos is None:
        return [] if ls.provider_mode == "lsp" else native_locations
    params: dict[str, Any] = {
        "textDocument": {"uri": uri},
        "position": {"line": outgoing_pos[0], "character": outgoing_pos[1]},
        **(extra_params or {}),
    }
    try:
        result = _run_external_lsp_operation(
            client,
            lambda: client.request(method, params),
            deadline_monotonic=deadline_monotonic,
        )
    except LSPTransportError:
        return native_locations
    load_text = _external_document_text_loader(ls, _resolve_workspace_root(ls, uri))
    external_locations = locations_from_external_payload(
        result,
        src_encoding=provider_enc,
        dst_encoding=dst_encoding,
        load_text=load_text,
    )
    if external_locations is None:
        return [] if ls.provider_mode == "lsp" else native_locations
    if ls.provider_mode == "lsp":
        return external_locations or native_locations
    deduped = {
        location_key(current): current for current in [*external_locations, *native_locations]
    }
    return list(deduped.values())


def _definitions_for_position(
    ls: TensorGrepLSPServer, uri: str, position: Position
) -> list[Location]:
    text = _document_text(ls, uri)
    # audit B13: pass ls for encoding-aware column conversion.
    resolved = _word_range_at_position(text, position, ls)
    if resolved is None:
        return []
    symbol, _ = resolved
    native_locations = [
        _definition_location_from_entry(ls, dict(current))
        for current in repo_map.build_symbol_defs_from_map(_get_repo_map(ls, uri), symbol).get(
            "definitions", []
        )
    ]
    return _external_locations_for_position(
        ls, uri, text, position, "textDocument/definition", native_locations
    )


def _safe_document_text(ls: TensorGrepLSPServer, uri: str) -> str | None:
    try:
        return _document_text(ls, uri)
    except (OSError, ValueError):
        return None


def _ast_spans_for_entry(
    entry: dict[str, Any], _uri: str, text: str
) -> tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]] | None:
    return lsp_rename_spans.extract_ast_identifier_spans_for_symbol(
        text, str(entry.get("file", "")), str(entry.get("name", ""))
    )


def _definition_location_from_entry(ls: TensorGrepLSPServer, entry: dict[str, Any]) -> Location:
    uri = _path_to_uri(str(entry["file"]))
    text = _safe_document_text(ls, uri)
    return lsp_symbol_ranges.definition_location_from_entry(
        entry,
        text=text,
        encoding=ls._position_encoding,
        path_to_uri=_path_to_uri,
        ast_spans=None if text is None else _ast_spans_for_entry(entry, uri, text),
    )


def _references_for_position(
    ls: TensorGrepLSPServer,
    uri: str,
    position: Position,
    *,
    include_declaration: bool = True,
) -> list[Location]:
    text = _document_text(ls, uri)
    resolved = _word_range_at_position(text, position, ls)
    if resolved is None:
        return []
    symbol, _ = resolved
    current_repo_map = _get_repo_map(ls, uri)
    native_locations = build_native_reference_locations(
        [
            dict(c)
            for c in repo_map.build_symbol_defs_from_map(current_repo_map, symbol).get(
                "definitions", []
            )
        ],
        [
            dict(c)
            for c in repo_map.build_symbol_refs_from_map(current_repo_map, symbol).get(
                "references", []
            )
        ],
        fallback_for_entry=_location_from_entry,
        text_for_uri=partial(_safe_document_text, ls),
        encoding=ls._position_encoding,
        include_declaration=include_declaration,
        ast_spans_for_entry=_ast_spans_for_entry,
    )
    return _external_locations_for_position(
        ls,
        uri,
        text,
        position,
        "textDocument/references",
        native_locations,
        extra_params={"context": {"includeDeclaration": include_declaration}},
    )


def _resolve_target_rename_snapshot(
    ls: TensorGrepLSPServer, uri: str, position: Position
) -> tuple[Path, dict[str, ConfinedDocument], ConfinedDocument, str, int, tuple[int, int]] | None:
    try:
        target_path = _uri_to_path(uri, resolve=False)
    except (OSError, ValueError):
        return None
    workspace_root = lsp_repo_root.rename_root(target_path, ls, _uri_to_path)
    to_path = partial(_uri_to_path, resolve=False)
    open_buffers = lsp_rename_spans.collect_open_buffers(
        list(_live_open_buffers(ls).items()), to_path, workspace_root
    )
    target_probe = lsp_rename_spans.collect_open_buffers([(uri, "")], to_path, workspace_root)
    target_key = next(iter(target_probe), None)
    if target_key is None:
        return None
    if target_key in open_buffers:
        target_doc = open_buffers[target_key]
    elif (loaded := lsp_rename_spans.read_confined_document(target_path, workspace_root)) is None:
        return None
    else:
        target_doc = loaded
        open_buffers[lsp_rename_spans.doc_key(loaded.resolved_path)] = loaded
    try:
        resolved = _word_cp_span_at_position(target_doc.text, position, ls)
    except UnicodeEncodeError:
        return None
    return None if resolved is None else (workspace_root, open_buffers, target_doc, *resolved)


def _workspace_edit_for_symbol(
    ls: TensorGrepLSPServer,
    uri: str,
    position: Position,
    new_name: str,
) -> WorkspaceEdit | None:
    # Audit MED (edit-outside-workspace): confine every rename edit — external provider OR
    # native — to the resolved workspace root, so a rename can never write to a file outside it.
    snapshot = _resolve_target_rename_snapshot(ls, uri, position)
    if snapshot is None:
        return None
    workspace_root = snapshot[0]
    if ls.provider_mode != "native":
        deadline_monotonic = repo_map._lsp_operation_deadline()
        client = _external_client_for_uri(ls, uri, deadline_monotonic=deadline_monotonic)
        if client is not None:
            provider_enc = provider_position_encoding(client)
            outgoing_pos = (
                translate_position(
                    snapshot[2].text,
                    position.line,
                    position.character,
                    src_encoding=ls._position_encoding,
                    dst_encoding=provider_enc,
                )
                if provider_enc is not None
                else None
            )
            if provider_enc is None or outgoing_pos is None:
                return None
            try:
                result = _run_external_lsp_operation(
                    client,
                    lambda: client.request(
                        "textDocument/rename",
                        {
                            "textDocument": {"uri": uri},
                            "position": {"line": outgoing_pos[0], "character": outgoing_pos[1]},
                            "newName": new_name,
                        },
                    ),
                    deadline_monotonic=deadline_monotonic,
                )
            except LSPTransportError:
                result = None
            if isinstance(result, dict) and result:
                # Audit M3 (file-op confinement): refuse the WHOLE edit fail-closed if any of
                # the five target fields (textDocument.uri, CreateFile.uri, RenameFile.oldUri/
                # newUri, DeleteFile.uri, changes-map keys) resolves outside the workspace root,
                # OR any documentChanges member is opaque. The old `edit_uris and all(...)`
                # guard collected nothing for file-ops and passed vacuously.
                if not _workspace_edit_refused(result, workspace_root):
                    load_text, load_kind = _external_confined_resource_loaders(
                        ls, workspace_root, open_buffers=snapshot[1]
                    )
                    converted = translate_workspace_edit(
                        result,
                        src_encoding=provider_enc,
                        dst_encoding=ls._position_encoding,
                        load_text=load_text,
                        uri_canonicalizer=_canonical_document_uri_key,
                        resource_kind_loader=load_kind,
                    )
                    if converted is None:
                        return None
                    try:
                        return get_converter().structure(converted, WorkspaceEdit)
                    except Exception:
                        pass
    resolved_plan = _resolve_native_rename_plan(
        ls, uri, position, new_name=new_name, snapshot=snapshot
    )
    if resolved_plan is None:
        return None
    return _build_workspace_edit_from_plan(ls, resolved_plan[0], new_name)


def _build_workspace_edit_from_plan(
    ls: TensorGrepLSPServer,
    rename_plan: lsp_rename_spans.NativeRenamePlan,
    new_name: str,
) -> WorkspaceEdit | None:
    """Build WorkspaceEdit directly from single-open ConfinedDocument snapshots."""
    document_changes: list[TextDocumentEdit] = []
    for current_key, spans_by_line in sorted(rename_plan.spans_by_file.items()):
        doc = rename_plan.docs_by_resolved.get(current_key)
        if doc is None:
            return None
        lines = split_lsp_lines(doc.text)
        edits: list[TextEdit] = []
        seen_ranges: set[tuple[int, int, int, int]] = set()
        for line_no, columns in sorted(spans_by_line.items()):
            if not (0 <= line_no < len(lines)) or not columns:
                return None
            edits.extend(
                _line_rename_edits(ls, line_no, lines[line_no], columns, new_name, seen_ranges)
            )
        edits.sort(key=lambda edit: (edit.range.start.line, edit.range.start.character))
        if edits:
            document_changes.append(
                TextDocumentEdit(
                    text_document=OptionalVersionedTextDocumentIdentifier(
                        uri=doc.uri,
                        version=None,
                    ),
                    edits=edits,
                )
            )
    if not document_changes:
        return None
    return WorkspaceEdit(document_changes=document_changes)


@server.feature(TEXT_DOCUMENT_DID_OPEN)  # type: ignore
def did_open(ls: TensorGrepLSPServer, params: DidOpenTextDocumentParams) -> None:
    """Document opened."""
    uri = params.text_document.uri
    ls.open_documents[uri] = params.text_document.text
    language_id = getattr(params.text_document, "language_id", None)
    if isinstance(language_id, str) and language_id.strip():
        ls.document_languages[uri] = language_id.strip()
    else:
        ls.document_languages.pop(uri, None)
    # audit I3: use LRU-bounded cache for reloadable lookups while keeping live open buffers.
    _lru_put(
        ls.documents_cache,
        uri,
        params.text_document.text,
        _DOCUMENTS_CACHE_MAX,
    )
    _invalidate_repo_map_cache(ls, uri)
    if ls.provider_mode != "native":
        _external_client_for_uri(ls, uri)


@server.feature(TEXT_DOCUMENT_DID_CLOSE)  # type: ignore
def did_close(ls: TensorGrepLSPServer, params: DidCloseTextDocumentParams) -> None:
    """Document closed — evict from all caches (audit I3)."""
    uri = params.text_document.uri
    ls.open_documents.pop(uri, None)
    ls.documents_cache.pop(uri, None)
    client_language_id = ls.document_languages.pop(uri, None)
    # repo_map_cache is keyed by repo root, not URI, so we invalidate via the
    # normal helper which resolves the root from the URI.
    _invalidate_repo_map_cache(ls, uri)
    if ls.provider_mode != "native":
        client: Any = None
        try:
            language = _infer_language(uri, client_language_id=client_language_id)
            if language is not None:
                workspace_root = _resolve_repo_root(_uri_to_path(uri), ls)
                client = ls.external_providers.get_client(
                    language=language, workspace_root=workspace_root
                )
        except Exception:
            pass
        if client is not None:
            try:
                client.close_document(uri=uri)
            except Exception:
                pass


def _position_to_offset(ls: TensorGrepLSPServer, text: str, position: Any) -> int:
    return _encoding_position_to_offset(ls._position_encoding, text, position)


def _apply_content_changes(ls: TensorGrepLSPServer, text: str | None, changes: Any) -> str | None:
    """Apply LSP content changes in order; None while the base document is still unknown."""
    for change in changes:
        change_range = getattr(change, "range", None)
        if change_range is None:
            text = cast(Any, change).text
            continue
        if text is None:
            # Unknown base: a ranged edit keeps it unknown (never fabricate a base from the
            # fragment); a later whole-document change still resets it.
            continue
        start = _position_to_offset(ls, text, change_range.start)
        end = max(start, _position_to_offset(ls, text, change_range.end))
        text = text[:start] + cast(Any, change).text + text[end:]
    return text


@server.feature(TEXT_DOCUMENT_DID_CHANGE)  # type: ignore
def did_change(ls: TensorGrepLSPServer, params: DidChangeTextDocumentParams) -> None:
    """Document changed."""
    if params.content_changes:
        uri = params.text_document.uri
        base_text = _live_open_document_text(ls, uri)
        new_text = _apply_content_changes(ls, base_text, params.content_changes)
        if new_text is None:
            # A ranged edit with no base document: never cache the bare fragment.
            _invalidate_repo_map_cache(ls, uri)
            return
        if uri in ls.open_documents or base_text is not None:
            ls.open_documents[uri] = new_text
        # audit I3: use LRU-bounded cache.
        _lru_put(ls.documents_cache, uri, new_text, _DOCUMENTS_CACHE_MAX)
        _invalidate_repo_map_cache(ls, params.text_document.uri)
        if ls.provider_mode != "native":
            client = _external_client_for_uri(ls, params.text_document.uri)
            if client is not None:
                # audit B15: pass the client-supplied version as a hint; the
                # client's did_change() method will enforce monotonicity itself.
                client.did_change(
                    uri=params.text_document.uri,
                    text=new_text,
                    version=int(getattr(params.text_document, "version", 1) or 1),
                )


@server.feature(TEXT_DOCUMENT_DID_SAVE)  # type: ignore
def did_save(ls: TensorGrepLSPServer, params: DidSaveTextDocumentParams) -> None:
    """Document saved."""
    # audit I3: promote to MRU so a just-saved document isn't first to be evicted.
    _lru_get(ls.documents_cache, params.text_document.uri)
    _invalidate_repo_map_cache(ls, params.text_document.uri)
    if ls.provider_mode != "native":
        client = _external_client_for_uri(ls, params.text_document.uri)
        if client is not None:
            client.did_save(uri=params.text_document.uri)


@server.feature(TEXT_DOCUMENT_DEFINITION)  # type: ignore
def definition(ls: TensorGrepLSPServer, params: DefinitionParams) -> list[Location]:
    """Return exact definition locations for the symbol under the cursor."""
    return _definitions_for_position(ls, params.text_document.uri, params.position)


@server.feature(TEXT_DOCUMENT_REFERENCES)  # type: ignore
def references(ls: TensorGrepLSPServer, params: ReferenceParams) -> list[Location]:
    """Return semantic references for the symbol under the cursor."""
    context = getattr(params, "context", None)
    include_declaration = (
        True if context is None else bool(getattr(context, "include_declaration", True))
    )
    return _references_for_position(
        ls,
        params.text_document.uri,
        params.position,
        include_declaration=include_declaration,
    )


def _resolve_native_rename_plan(
    ls: TensorGrepLSPServer,
    uri: str,
    position: Position,
    new_name: str | None = None,
    snapshot: tuple[Any, ...] | None = None,
) -> tuple[NativeRenamePlan, ConfinedDocument, str, int, tuple[int, int]] | None:
    snap = snapshot or _resolve_target_rename_snapshot(ls, uri, position)
    if snap is None:
        return None
    workspace_root, open_buffers, target_doc, symbol, req_line, req_span = snap
    _invalidate_repo_map_cache(ls, uri)
    current_repo_map = _get_repo_map(ls, uri)
    lookup_symbols = [symbol]
    if target_doc.resolved_path.suffix.lower() in {".php", ".phtml"}:
        seen_syms = {symbol}
        for current in current_repo_map.get("symbols", []):
            sym_name = str(current.get("name", ""))
            if sym_name and sym_name.lower() == symbol.lower() and sym_name not in seen_syms:
                seen_syms.add(sym_name)
                lookup_symbols.append(sym_name)
    defs_payload = repo_map.build_symbol_defs_from_map(current_repo_map, symbol)
    refs_payload = repo_map.build_symbol_refs_from_map(current_repo_map, symbol)
    for alt in lookup_symbols[1:]:
        defs_payload = lsp_rename_spans.merge_rename_payload(
            defs_payload, repo_map.build_symbol_defs_from_map(current_repo_map, alt), "definitions"
        )
        refs_payload = lsp_rename_spans.merge_rename_payload(
            refs_payload, repo_map.build_symbol_refs_from_map(current_repo_map, alt), "references"
        )
    rename_plan = lsp_rename_spans.build_native_rename_plan(
        workspace_root=workspace_root,
        current_repo_map=current_repo_map,
        defs_payload=defs_payload,
        refs_payload=refs_payload,
        symbol=symbol,
        open_buffers=open_buffers,
        new_name=new_name,
        notify=partial(lsp_rename_spans.show_rename_refusal, ls),
        request_doc_key=lsp_rename_spans.doc_key(target_doc.resolved_path),
        request_line=req_line,
        request_span=req_span,
    )
    return None if rename_plan is None else (rename_plan, target_doc, symbol, req_line, req_span)


@server.feature(TEXT_DOCUMENT_PREPARE_RENAME)  # type: ignore
def prepare_rename(
    ls: TensorGrepLSPServer,
    params: PrepareRenameParams,
) -> Range | PrepareRenamePlaceholder | PrepareRenameDefaultBehavior | None:
    """Return the renamable symbol range under the cursor."""
    snapshot: (
        tuple[Path, dict[str, ConfinedDocument], ConfinedDocument, str, int, tuple[int, int]] | None
    ) = None
    if ls.provider_mode != "native":
        snapshot = _resolve_target_rename_snapshot(ls, params.text_document.uri, params.position)
        if snapshot is None:
            return None
        deadline_monotonic = repo_map._lsp_operation_deadline()
        client = _external_client_for_uri(
            ls, params.text_document.uri, deadline_monotonic=deadline_monotonic
        )
        if client is not None:
            provider_enc = provider_position_encoding(client)
            outgoing_pos = (
                translate_position(
                    snapshot[2].text,
                    params.position.line,
                    params.position.character,
                    src_encoding=ls._position_encoding,
                    dst_encoding=provider_enc,
                )
                if provider_enc is not None
                else None
            )
            if provider_enc is None or outgoing_pos is None:
                return None
            try:
                result = _run_external_lsp_operation(
                    client,
                    lambda: client.request(
                        "textDocument/prepareRename",
                        {
                            "textDocument": {"uri": params.text_document.uri},
                            "position": {"line": outgoing_pos[0], "character": outgoing_pos[1]},
                        },
                    ),
                    deadline_monotonic=deadline_monotonic,
                )
            except LSPTransportError:
                return None
            return translate_prepare_rename_result(
                result,
                snapshot[2].text,
                src_encoding=provider_enc,
                dst_encoding=ls._position_encoding,
            )
    resolved_plan = _resolve_native_rename_plan(
        ls, params.text_document.uri, params.position, snapshot=snapshot
    )
    if resolved_plan is None:
        return None
    _plan, target_doc, symbol, req_line, (start_cp, end_cp) = resolved_plan
    lines = split_lsp_lines(target_doc.text)
    if not (0 <= req_line < len(lines)):
        return None
    return PrepareRenamePlaceholder(
        range=Range(
            start=Position(line=req_line, character=_from_cp_col(ls, lines[req_line], start_cp)),
            end=Position(line=req_line, character=_from_cp_col(ls, lines[req_line], end_cp)),
        ),
        placeholder=symbol,
    )


@server.feature(TEXT_DOCUMENT_RENAME)  # type: ignore
def rename(ls: TensorGrepLSPServer, params: RenameParams) -> WorkspaceEdit | None:
    """Return a workspace edit that renames a symbol across known definitions and references."""
    return _workspace_edit_for_symbol(
        ls, params.text_document.uri, params.position, params.new_name
    )


@server.feature(TEXT_DOCUMENT_DOCUMENT_SYMBOL)  # type: ignore
def document_symbol(
    ls: TensorGrepLSPServer, params: DocumentSymbolParams
) -> list[DocumentSymbol | SymbolInformation]:
    """Return document symbols for the current file."""
    return _document_symbols_for_uri(ls, params.text_document.uri)


@server.feature(WORKSPACE_SYMBOL)  # type: ignore
def workspace_symbol(
    ls: TensorGrepLSPServer, params: WorkspaceSymbolParams
) -> list[SymbolInformation]:
    """Return workspace symbols matching the query."""
    # audit B16: resolve initialized roots first; fall back to live buffers/cache/cwd.
    roots = resolve_initialized_workspace_roots(
        ls, uri_to_path=_uri_to_path, resolve_repo_root=partial(_resolve_repo_root, ls=ls)
    )
    if roots:
        return _workspace_symbols(ls, params.query, roots=roots)
    path_hint = next(iter(_live_open_buffers(ls)), None) or next(reversed(ls.documents_cache), None)
    return _workspace_symbols(ls, params.query, path_hint=path_hint)


@server.feature(INITIALIZE)  # type: ignore
def initialize(ls: TensorGrepLSPServer, params: InitializeParams) -> None:
    """Synchronize our column-conversion encoding with the client (audit B13).

    ``@server.feature(INITIALIZE)`` is pygls' documented extension point for
    the ``initialize`` request. pygls' own built-in handling
    (``LanguageServerProtocol.lsp_initialize``) negotiates the position
    encoding and builds ``ls.workspace`` with it *before* invoking this
    handler, and finalises + returns the ``InitializeResult`` only *after*
    this handler returns — see ``_negotiate_position_encoding`` for why
    ``params`` itself is not re-inspected here.
    """
    ls._client_sends_folders = bool(getattr(params, "workspace_folders", None))
    ls.workspace_root_uris = resolve_initialized_workspace_paths(params)
    _negotiate_position_encoding(ls)


def _negotiate_position_encoding(ls: TensorGrepLSPServer) -> None:
    """Adopt the position encoding pygls negotiated for this session (audit B13).

    Previously dead code: nothing called this function, so ``ls._position_encoding``
    stayed at its "utf-16" default forever, and the column-conversion helpers
    (``_to_cp_col`` / ``_from_cp_col``) silently mis-converted columns for any
    client that negotiated "utf-8" or "utf-32" on a line with non-ASCII text
    before the target column.

    pygls (>=1.1.0; confirmed against both pygls==2.0.1, the version pinned in
    uv.lock, and pygls==2.1.1) already negotiates the encoding itself inside
    ``LanguageServerProtocol.lsp_initialize``
    — see ``pygls.capabilities.ServerCapabilitiesBuilder.choose_position_encoding``
    — by walking the client's ``general.positionEncodings`` *in the client's own
    preference order* and picking the first one pygls also supports (utf-8,
    utf-16, or utf-32), defaulting to "utf-16" when the capability is absent or
    empty. That negotiated value is what pygls both (a) uses to construct
    ``ls.workspace`` before any user ``INITIALIZE`` handler runs, and (b)
    unconditionally reports back to the client as
    ``InitializeResult.capabilities.positionEncoding`` — fixed at negotiation
    time, before a user ``INITIALIZE`` handler is even invoked, so nothing a
    user handler does can change what gets reported.

    We therefore mirror ``ls.workspace.position_encoding`` — the exact value
    pygls will report — onto ``ls._position_encoding`` instead of re-deriving
    our own answer from the raw client capabilities a second time. A second,
    independent negotiation algorithm could disagree with pygls' own choice
    (e.g. by not respecting the client's preference order the way pygls does)
    and silently reintroduce the very client/server encoding mismatch this fix
    is meant to close.
    """
    try:
        encoding = ls.workspace.position_encoding
    except RuntimeError:
        # Defensive only: pygls always creates ls.workspace before invoking a
        # user INITIALIZE handler, so this is unreachable via the real
        # initialize dispatch. Guards a direct/out-of-band call.
        encoding = None
    raw_value = getattr(encoding, "value", encoding)
    ls._position_encoding = str(raw_value).strip().lower() if raw_value else "utf-16"


def run_lsp() -> None:
    """Start the pygls language server on standard IO."""
    server.provider_mode = os.environ.get("TG_LSP_PROVIDER", "native").strip().lower() or "native"
    server.start_io()


if __name__ == "__main__":
    run_lsp()
