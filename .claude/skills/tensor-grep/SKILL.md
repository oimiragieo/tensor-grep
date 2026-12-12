---
name: tensor-grep
description: Search a repository, inspect symbols and callers, and prepare a bounded edit investigation with tensor-grep.
---

# Use tensor-grep

Use `tg` to find relevant files and inspect the evidence before editing. Start with
`tg --version` and `tg --help` (which shows the 12-command core workflow: `search`, `find`, `run`, `scan`, `orient`, `defs`, `callers`, `blast-radius`, `prepare`, `diff-impact`, `checkpoint`, `mcp`; run `tg --help-all` for all commands); installed entry points and optional dependencies
affect available features. Planning/orientation commands default to plain text unless `--json` is passed.

This guidance was checked against v2.1.11+. Native `--version` prints `tg X.Y.Z`;
the Python launcher prints `tensor-grep X.Y.Z`. Record the artifact and package
origins separately. MCP's `serverInfo.version` is its contract version (1.38.0),
not the installed CLI version; call `tg_mcp_capabilities` for both values. By default,
`tg mcp` exposes the 14-tool compact surface (`TG_MCP_LEGACY_TOOLS=1` opts into all 61 tools),
including `tg_explore` (`mode="fast_context"` bounded span compaction) and `tg_batch` step
pipelines (pass step objects in `queries=[...]`, not `steps`; supports `$prev.<field>`, `$steps[i].<field>`, and `return_final_only=True`).

## Choose a command

```text
tg orient REPO_PATH --json
tg search 'pattern' REPO_PATH --rank --json
tg source REPO_PATH SYMBOL
tg callers REPO_PATH SYMBOL --json
tg prepare REPO_PATH 'task description' --json
tg file-api REPO_PATH/src/example.py --json
tg freshness REPO_PATH --json
tg sql REPO_PATH --query-file query.sql --json
tg dogfood --all --json
tg agent REPO_PATH 'investigate symbol' --plan-hops --grounding local --json
tg orient REPO_PATH --json --compact
tg find --hybrid 'task description' REPO_PATH --json
tg find 'task description' REPO_PATH --grounding off --rerank auto --json
```

Symbol commands use path-first order. Search takes the pattern before the path.
Pass an explicit project or source directory; narrow large scans to a subtree.
Quote structural patterns containing `$NAME`, especially in PowerShell.
For multiline regexes (`tg search -U`) on Windows CRLF files, use `\r?\n` instead of `\n`.

Inspect the selected file and line before making a change. Ranking identifies
candidates; it does not establish correctness. A zero-caller result is not proof
of dead code: callbacks, decorators, dispatch tables, and dynamic imports may not
be resolved.

## Interpret bounded output

Check `result_incomplete` for incomplete analysis. Separately, `output_limit`
describes display-only omissions such as caller, file, test-file, and import-consumer
counts. Text output prints `OUTPUT LIMITED` on stdout for this condition.
Increase the corresponding output limit when needed; do not treat an omitted
entry as evidence of absence.

For `tg scan`, inspect `partial` and `partial_reason` even when the command
exits `0`. Backend-reported skipped input is disclosed in JSON/MCP and text;
SARIF marks the invocation unsuccessful. Partial findings do not prove the
remaining scope is clean.

Malformed regex output can suggest fixed-string search. If the query is literal,
retry with `-F`; the hint does not automatically change regex semantics.

With `TG_RRF_SYMBOLS=1`, `tg search --rank` and `tg find` can combine lexical
ranking with parser-backed exact declaration evidence. Inspect `rank_fusion`
when supplied and its completeness/fallback
metadata. Dense ranking is optional; a disclosed BM25 fallback is useful lexical
output, not semantic-model execution.

Use `tg context-render REPO_PATH 'query' --render-profile focused --json` for
shorter declaration excerpts. Inspect `omitted_sections`, `truncated`, and line
maps, then read the full source before editing. Focused excerpts do not establish
data-flow completeness; `tg agent` does not accept `--render-profile`. For JSON
token reduction on `agent`, `defs`, `impact`, `refs`, `callers`, and `blast-radius`,
pass `--detail compact` (omits verbose diagnostic/telemetry blocks while preserving
`result_incomplete`, `resolution_gaps`, and primary results). On `orient`,
`edit-plan`, and `agent`, `--compact` (with `--json`, incompatible with
`--citations`) guarantees `<= 4000` UTF-8 bytes while preserving required
capsule safety fields (`primary_target`, `context_consistency`, `omissions`,
`rollback`, `call_site_evidence`). `tg find --hybrid` uses confined SQLite
FTS5 + adaptive IDF-weighted RRF without requiring dense model downloads, and
`tg prepare` / incremental graph sync auto-creates `.tg_cache/.gitignore` so
clean repositories stay unpolluted.

A command deadline may stop new work without imposing a hard process timeout.
Automation should impose its own external timeout.

`tg find` and `tg agent` accept `--grounding off|local|registry` (default local).
Inspect dependency constraints, lockfile provenance, omissions, and API evidence;
registry mode explicitly requests bounded network metadata and never proves API compatibility.
Use `--grounding registry` only when registry requests and receipt cache writes are intended.
`tg agent --plan-hops` reuses existing evidence for up to three investigation stages.
Preserve its ambiguity and partial status before choosing a target. See
[investigation evidence](../../../docs/investigation.md) for the supported metadata slice.
Native cross-encoder ordering is optional: explicitly install its assets using
`tg install-dense --reranker`, then select `--rerank cross-encoder` to require scoring.
`--rerank auto` discloses unavailable assets and retains the prior ordering.

## Prepare and verify changes

Use returned validation suggestions as a starting point, then run checks appropriate
to the actual diff. Review proposed edits and checkpoint scope before applying them.
`tg prepare REPO_PATH 'task description' --out capsule.json --json` persists the
capsule; `--claim` also submits its advisory coordination claim. Check validation
runner evidence and `ask_user_before_editing` before choosing a target.
For already-authorized, reversible edits in non-interactive automation, do not ask for confirmation again: make the change directly and report the result instead of
ending with "want me to apply this?". This does not authorize destructive operations.

For fast local environment diagnostics without external LSP/PyPI network probes, run
`tg doctor . --fast --json` (checks `promotion_proof`, `native_embeddings_ready`, `stale_managed_bridges`, and LSP proof gates).
`tg lsp-setup` auto-installs 4 Node-managed LSPs (`python`/`javascript`/`typescript`/`php`), discovers 4 system `PATH` LSPs (`c`/`cpp`/`java`/`lua`), opts into 3 toolchain LSPs (`rust`/`go`/`csharp`) with `--include-toolchain-providers`, and detects 2 external OS/SDK LSPs (`kotlin`/`swift` via `PATH` or macOS `xcrun`); `tg lsp-setup --json` emits a structured `summary`, and `lsp_hint` / `tg doctor --with-lsp --json` surface missing optional LSPs (parser-backed Python/JS/TS/Rust/Go/Java/PHP/C#/C/C++ use `tree-sitter fallback`, non-parser `kotlin`/`swift`/`lua` disclose `text/regex fallback`, and multi-language queries matching both—such as Go + Kotlin—disclose mixed `tree-sitter/text fallback` without hinting unrelated files; a component-less `rustup` `rust-analyzer` proxy reports structured `command_source: "rustup_proxy_missing_component"`, `lsp_missing_component_remediation`, and `not_lsp_proof_reason` in `tg doctor --with-lsp --json` and `command_source` + `remediation` in `tg lsp-setup --json`, while navigation commands surface human-readable `rustup component add rust-analyzer` and `tg lsp-setup --include-toolchain-providers` text in the `lsp_hint` string).
On `v2.1.9+` Windows managed installs, `tg update` short-circuits in a few seconds when already current and permits detached post-exit activation cleanly.
`tg freshness REPO_PATH --json` reports `stale_session_count` and `unified_cache_stale` separately alongside `stale_count`, always includes `stale_views`, and emits `remediation` whenever corrective action is needed (omitted when fresh; e.g., `tg prepare <path> '<query>'` for stale `.tg_cache/manifest_v1.json` or `tg session refresh <session_id> <path>` for stale sessions).
For persisted code maps, pass `tg codemap REPO_PATH --dry-run` (or `--no-write`) for a read-only preview without writing files to disk.
For minimal change-slice verification, run `tg review-bundle verify <BUNDLE> --require-change-slice`
(optionally pinned with `--expect-slice-digest <SHA256>`). When testing or dogfooding against a disposable temporary
directory on Windows, run `tg session daemon stop <TEMP_DIR>` before deleting the
directory so an auto-started session daemon does not hold an open directory handle.

Use [REFERENCE.md](REFERENCE.md) for sessions, checkpoints, and structural search.
For response contracts and optional features, read
[the harness API](../../../docs/harness_api.md) and
[experimental features](../../../docs/EXPERIMENTAL.md).
