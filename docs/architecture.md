# Architecture

`tensor-grep` (`tg`) has a Rust command-line program and a Python package. Which one receives a command first depends on how the user installed it. The command names are designed to feel like one tool, but the two installation entry points do not have identical startup and dependency paths.

## Follow a request

```mermaid
flowchart TD
  U[User or tool] --> F{Installed front door}
  F -->|Managed native binary| R[Rust CLI]
  F -->|Python package| P[Python CLI]
  P -->|Eligible delegated command| R
  R -->|Text search| S{Selected engine}
  S --> RG[rg, when eligible]
  S --> CPU[Native CPU]
  S --> IDX[Trigram index]
  S --> GPU[Optional GPU route]
  R -->|Python-backed command| SIDE[Managed Python sidecar]
  R -->|tg run AST path| AST[AST workflow]
  P --> AST
  P --> OTHER[Python command or backend]
```

The diagram is a map, not a complete routing specification. Some commands have early passthrough paths, and `tg run` has an AST path. The maintained conditions are in [routing policy](routing_policy.md).

### Plain-English command-to-component map

| When you run… | Which component handles it | Files read / written |
|---|---|---|
| `tg search` / `tg PATTERN PATH` | Rust native router (`rg`, `NativeCpuBackend`, `TrigramIndex`, or opt-in GPU) or Python fallback (`CPUBackend`, single-pass regex + fail-closed `BackendExecutionError`) | Reads target files; with `--index`, reads/writes HMAC-verified `.tg_cache/index_v1/*.tg_index` |
| `tg find` | Python retrieval (`SQLite FTS5` + RRF for `--hybrid`; optional local dense / ONNX cross-encoder) | Reads target files; never downloads models automatically |
| `tg run` / `tg scan` | Native Rust AST engine (`SWHForest` `SWHF2` cache) or Python `ast-grep` / tree-sitter backends | Reads target files + `.tg_cache/ast/`; writes source files **only** with `--rewrite --apply` (contained validation children) |
| `tg orient` / `tg defs` / `tg callers` / `tg blast-radius` / `tg file-api` | Python symbol-graph services (`cli/navigation/` + tree-sitter + optional warm LSP pool) | Reads source files + `.tg_cache/symbols_v1/` + `.tg_cache/manifest_v1.json` |
| `tg prepare` / `tg agent` / `tg diff-impact` | Python agent planner (`cli/agent/`) + confined TDAD test graph (`.tg_cache/graph_v1/tdad_tests.sqlite3`) | Read-only over source files; persists capsule only when `--out FILE` is passed |
| `tg session` / `tg checkpoint` | Local state manager (`cli/state/`) | Reads/writes `.tensor-grep/sessions/` or durable `.tensor-grep/checkpoints/` |
| `tg mcp` | Modular `MCPServer` (`cli/mcp/`, contract `1.43.0`, 14 compact tools by default) | Confined strictly to MCP workspace root; blocks `lint_cmd`/`test_cmd` unless opted in |

## The two installation entry points

- **Managed native install:** the released native binary is the `tg` front door. It handles native text search and can hand Python-backed commands to the managed Python sidecar. A sidecar is a separate process used to provide commands implemented in Python.
- **Python package install:** the console command starts through Python. It can use packaged Rust extensions for supported native functionality, and some features that require a standalone executable need an explicitly configured native binary.

Within the Rust executable, both the bare positional search form (`tg PATTERN PATH`) and command form (`tg search PATTERN PATH`) can lead to the text-search router. These are two parser forms inside one binary; they are separate from the native-versus-Python installation choice. `tg run` follows an AST workflow path. Do not infer the implementation for a command from its name alone; see the route details for current behavior.

## Search engines and limits

The search router can select `rg`, native CPU search, a trigram index, an AST backend, or optional GPU paths according to flags, output shape, available tools, and project state. A backend is the engine that performs the request. Routing is conditional, so a release containing a GPU-related build configuration does not mean GPU is the default or that every search uses it.

The trigram index records character groups to narrow which files need a full scan. Current builds store per-corpus trigram indexes under `.tg_cache/index_v1/<hash>.tg_index` (retaining compatibility with legacy root `.tg_index` files). It can narrow some compatible text searches; whether it is used depends on the query and route. For exact flags and fallbacks, use [routing policy](routing_policy.md).

AST workflows parse source into an abstract syntax tree (AST), then match or analyze code structure. Parser and language coverage constrain what can be found. Call graphs and caller lists can have unresolved or bounded results, so an absent edge is not proof that no caller exists. Orientation scores suggest central files or entry points from available signals; they are not proof of runtime importance or safety.

## From a question to relevant code

Commands such as `tg context` and `tg prepare` use Python services to gather and rank
candidate files and symbols. A **symbol** is a named code element, such as a function
or class. Query words, symbol matches, filenames, and relationships between code elements
help select useful results. Production files, tests, generated code, and vendored code
can receive different treatment. Exact symbol evidence takes priority over a filename
phrase match.

The selected results must fit an output budget. This makes them practical to read or
send to an assistant, but it also means that relevant code may be omitted. `tg prepare`
also uses bounded lazy graph expansion (reusing warm cached views under `.tg_cache/`
when fresh and rebuilding degraded views automatically) and optional `FastContext`
multi-turn parallel span compaction (`tg_explore(..., mode="fast_context")`), while
`tg diff-impact` combines a confined source-to-test map (`.tg_cache/graph_v1/tdad_tests.sqlite3`)
with AST dependency edges to compute a change risk score and minimal change slice.
Optional warm LSP enrichment uses a bounded 10-language client pool (`capacity=12`).
Sessions reuse project snapshots for repeated requests; refreshing a session updates
its view after files change. Ranking and caching do not establish that a proposed edit is correct.

## CLI and MCP access

People can read command output in a terminal. Scripts can request structured JSON or
NDJSON where supported. **MCP** (Model Context Protocol) lets a compatible assistant
call the tool's search and analysis functions through `tg mcp`. These interfaces share
underlying services, while their public input and output contracts are documented in
the [harness API](harness_api.md). Running an MCP server does not by itself grant a
client permission to apply every proposed change.

By default, `tg mcp` starts an `MCPServer` (`mcp>=2`) exposing 14 compact tools (set `TG_MCP_LEGACY_TOOLS=1` for the full 61-tool legacy surface; `tg_discover_tools` searches the full catalog, and `tg_batch` chains multi-step pipelines). The registered tool list is
the source of truth; clients can discover it through MCP, and the
[API reference](harness_api.md#mcp-tool-responses) describes the available operations.

## Local state has different purposes

| Location | Purpose | How to treat it |
|---|---|---|
| OS user state (`machine_key`, `~/.tensor-grep/keys/`) | Per-user OS-CSPRNG `machine_key` (HMAC-SHA256 cache auth) and Ed25519 signing keys | Private owner-only key material (`0600` on Unix / owner-only DACL on Windows); never stored in a checkout |
| `.tg_cache/manifest_v1.json` | HMAC-signed unified cache manifest linking index, AST, symbol, and graph views | Rebuildable cache metadata; verified fail-closed before reuse |
| `.tg_cache/index_v1/<hash>.tg_index` (legacy `.tg_index`) | Native trigram index files authenticated with `machine_key` for eligible text searches | Rebuildable search data; invalid or unsigned entries fail closed and rebuild |
| `.tg_cache/ast/` | AST project data (`project_data_v6.json` and `SWHForest` `SWHF2` caches), authenticated with `machine_key` | Rebuildable parser and project data; separate from the text index |
| `.tg_cache/symbols_v1/` | Content-addressed symbol products and SQLite generation metadata | Rebuildable symbol cache; reconciled against file content |
| `.tg_cache/graph_v1/tdad_tests.sqlite3` | Confined source-to-test dependency graph used by `tg diff-impact` and `tg prepare` | Rebuildable graph cache; invalidated when repository content changes |
| `.tg_cache/.gitignore` | Auto-created ignore file (`*`) keeping generated caches out of `git status` | Managed cache hygiene file; does not alter repository `.gitignore` |
| `.tensor-grep/sessions/` | Persisted session metadata and snapshots | State for reusable project context; inspect before cleanup |
| `.tensor-grep/checkpoints/` | Saved file contents and metadata for rollback | Durable recovery material; do not delete when clearing caches |
| Resident worker memory & loopback bearer token | Optional in-process AST data (`TG_RESIDENT_AST=1`) authenticated with a per-worker `0600` OS-CSPRNG bearer token | Volatile and experimental; enforces 15s deadline, 64 KiB/16 MiB caps, and canonical root confinement |

Native rewrite apply validation isolates child commands in Unix process groups (`setsid`/`killpg` plus Linux `PR_SET_PDEATHSIG`) or Windows Job Objects so timed-out validation steps cannot leave orphaned background processes. Optional `CybertBackend` log classification requires explicit configured model/vocab paths and does not fall back to a bare `vocab.txt` in the current working directory.

Some session requests may use an optional daemon response cache. That cache is scoped to daemon requests and is not the checkpoint store. See [cache management](runbooks/cache-management.md) before removing local state and [session daemon protocol](session_daemon_protocol.md) for session behavior.

## Persisted semantic index library

`src/tensor_grep/core/semantic_index.py` is retained as a library-only component.
Its `build_and_save` and `load_or_warn` APIs persist chunk-BM25 data under
`.tg_semantic_index/` (`bm25_chunks.json` and `bm25_meta.json`). This store is
separate from the native trigram `.tg_index` and the AST project cache.

The persisted semantic index is not wired into production CLI, MCP, or session
requests. There is no `tg index` command for this store; `tg search --rank` ranks
in memory. Keeping the library does not promise persisted acceleration for those
commands, and the absence of an in-repository caller does not establish that an
exported library API is unused by downstream applications.

Loads check the schema, chunker mode, and a fingerprint over sorted source paths
and modification times. A mismatch warns and returns `None` so callers can choose
an in-memory fallback rather than serve stale data. The library's corpus is not
size-capped; applications must bound input when they need a resource limit.

## Source map

| Area | Role |
|---|---|
| `rust_core/src/cli_app/` | Modular native CLI parser, command dispatch, help (`tg --help` / `--help-all`), and output formatting |
| `rust_core/src/native_search/` | Modular native CPU search, directory walk, binary detection, and output emitters |
| `src/tensor_grep/cli/routers/` | Python CLI command routers (`typer>=0.26` compatible) |
| `src/tensor_grep/cli/navigation/` | Symbol lookup, callers, refs, and blast-radius handlers |
| `src/tensor_grep/cli/agent/` | Orientation, context capsules, edit-plan, and `prepare` workflows |
| `src/tensor_grep/cli/mcp/` | Modular `MCPServer` (`mcp>=2`) 14-tool compact surface and `tg_batch` |
| `src/tensor_grep/cli/state/` | Sessions, rollback checkpoints, and `.tg_cache/` state management |
| `src/tensor_grep/backends/` | Backend interfaces and implementations |
| `src/tensor_grep/core/` | Shared Python core logic |
| `tests/` | Tests for command contracts and behavior |
| `scripts/` | Build, release, validation, and maintenance tools |

Repository walks use `src/tensor_grep/cli/repo_map_gitignore.py`
for private gitignore matching. Its result distinguishes an ignored path, an explicit
re-inclusion, and no matching rule so nested rules retain their existing precedence.
The module owns the single 64-entry matcher cache; `repo_map.py` reexports the same
objects and clears that cache before rebuilding a repository map. Matching uses
`pathspec`, including character classes and escaped markers. Empty or invalid rules
do not discard valid sibling rules. Walks skip symlinks and Windows reparse-point
entries, including directory junctions.

An explicitly selected symlink/reparse root is resolved once before native CPU traversal. Readers
then retain parent directory handles and refuse links encountered beneath that root. Python
fallback uses the Rust opener on Windows and handle-relative `openat` traversal on POSIX.

Reverse-import expansion distinguishes confirmed edges from uncertain candidates.
Unresolved, unreadable, unsupported, and over-budget evidence stays heuristic and
appears in partial graph coverage and resolution gaps. A concrete import of a weak
query hit does not establish a strong association with that query. Valid definition
origins retain their incoming edges even when their own outgoing imports are unresolved.
Deadlines gate new reads and parsing; an operation already running remains synchronous.

## Contracts and implementation detail

[Contracts](CONTRACTS.md) is the canonical source for compatibility promises, completeness fields, state behavior, and failure semantics. [Harness API](harness_api.md) documents machine-readable output. [Experimental features](EXPERIMENTAL.md) identifies behavior outside stable guarantees. This overview intentionally avoids duplicating the full routing table and contract ledger.
