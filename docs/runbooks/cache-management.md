# Cache management

`tensor-grep` writes several kinds of local state. Identify the specific item before removing anything: search caches can be rebuilt, session files hold reusable context, and checkpoints contain saved file contents for rollback.

## Find the relevant state

Paths below are relative to a project root unless otherwise noted.

| Path | Purpose | Safe assumption |
|---|---|---|
| `.tg_cache/index_v1/<hash>.tg_index` (legacy fallback `.tg_index`) | Native trigram index (`machine_key` HMAC-authenticated) for eligible repeated text searches | Rebuildable search data |
| `.tg_cache/manifest_v1.json` | Signed `CodeNib` unified cross-view cache manifest | Rebuildable cache metadata |
| `.tg_cache/ast/project_data_v6.json` | `machine_key` HMAC-authenticated AST project cache (alongside `SWHForest` `SWHF2` caches) | Rebuildable AST data |
| `.tg_cache/symbols_v1/metadata.sqlite3` | Content-addressed whole-file symbol/import products and transactional generation/Merkle metadata | Rebuildable symbol data |
| `.tg_cache/graph_v1/tdad_tests.sqlite3` | `TDAD` source-to-test pre-change dependency map | Rebuildable graph data |
| `.tensor-grep/sessions/` | Persisted session metadata and snapshots | May contain context you intend to reuse |
| `.tensor-grep/checkpoints/` | Saved checkpoint metadata and file snapshots | Recovery data; preserve it unless you intend to remove those recovery points |

**Quick rule of thumb for newcomers:** individual cache files under `.tg_cache/` can be removed and rebuilt safely (follow the targeted removal commands below), whereas `.tensor-grep/checkpoints/` holds your rollback snapshots and should never be deleted to clear a search cache.

The names are similar, but `.tg_index` is a file and `.tg_cache/ast/` holds AST data. `tg calibrate` measures CPU/GPU crossover behavior; it does not create or warm either cache.

Repository-map builds reconcile bounded source contents and reuse unchanged whole-file
symbol products under `.tg_cache/symbols_v1/`. A selected file uses its discovered project
root for this cache; a directory uses the selected directory. Keys include content,
parser/schema versions, scope, parsing limits, and ancestor ignore configuration. This
works without Git and includes untracked source files. Additions, deletions, renames, and
same-size edits with preserved mtimes are reconciled on the next build. Runtime
`.tg_cache` directories are excluded from repository scan counts and file budgets.
Before publishing cache data, the owned `symbols_v1` directory receives a no-clobber
`.gitignore` containing `*`, keeping generated cache files out of Git worktree status.
Existing cache ignore files are preserved; links or unsafe metadata prevent persistence.
Project `.gitignore` and `.git/info/exclude` files are not modified.

Raw repository-map output (`tg map PATH --json`) includes `symbol_cache` receipts for the
content-reconciliation route, cache hits/misses, source bytes read, and generation Merkle
root. Derived symbol and capsule responses retain stable schema, freshness, authentication,
and snapshot provenance plus coverage evidence. Runtime counters, cache paths, status, and
Merkle observations stay on raw maps. Symbol answers use the existing coverage rule: parse-cap
gaps block empty answers and remain disclosed alongside found answers. Context capsules still
report partial source coverage. Use
the raw map receipts to verify cold misses and warm hits or measure reconciliation;
do not infer cache inactivity from counters absent in `tg defs` or capsule output.
Existing session changesets lack a trusted
watcher sequence or overflow receipt, so they do not authorize skipping reconciliation.
The cache records verified per-file observations; it does not provide a filesystem-wide
snapshot. Files detected changing during extraction or final verification are omitted,
with `partial` and `symbol_cache_coverage` reporting the reason. Deadlines and file caps
remain active. Corrupt entries/databases are rebuilt and recovery is disclosed; refused
cache writes or lock contention retain freshly parsed results and disclose that the
generation was not persisted. No fixed latency is promised.

Cache publication replaces a directory entry atomically for readers; it is not a
conditional compare-and-swap of an existing file object. Cooperative symbol-cache
writers serialize through the bounded cache lock. Pinned/verified parents, linked-file
refusals, and atomic no-clobber publication protect path confinement and absent targets.
A concurrent process running as the same OS user can still swap an existing destination
between its final identity check and replacement; that raced entry may be replaced.
Replacement does not write through an existing inode or hardlink.

On Windows, the temporary stays open with external write/delete access denied and is
published and cleaned up through that same object handle. POSIX keeps the temporary
descriptor open and verifies the published inode and SHA-256 bytes before reporting
success. This detects source substitution after possible publication, rather than
preventing all same-user source races: raced bytes may briefly be visible before the
write is refused. Detected substituted temporaries are left untouched and the ownership
mismatch is reported. POSIX cleanup still has a same-user mutation window between its
identity check and unlink; Windows cleanup acts on the held object. These guarantees
apply to optional rebuildable caches, not to arbitrary concurrent same-user cache
mutators or authenticated parser provenance.

Cached symbol products, native trigram mmap indexes, `SWHForest` (`SWHF2`) caches, and `.tg_cache/ast/project_data_v6.json` carry a machine-private HMAC-SHA256 authenticated by the per-user OS-CSPRNG `machine_key`;
checkout-provided checksums cannot establish parser-backed evidence. The signing key
uses the OS account's private state location (`0600` on Unix with NFS-safe lockfile rotation for permissive upgrades, and handle-bound owner-only DACLs on Windows) and is never stored in the checkout.
Empty 0-byte keys, symlinked keys, or keys that fail ownership, permissions, or confinement checks fail closed:
queries parse fresh sources and disclose that persistent reuse is unavailable.
Unsigned or tampered legacy entries are rebuilt. Generation/Merkle values describe observed
contents and are not signatures establishing parser provenance.

Sessions capture bounded content SHA-256 receipts tied to the map's source generation.
Warm retrieval validates captured files even when mtimes and sizes are unchanged;
legacy snapshots require refresh. A source changing between map construction and
snapshot capture prevents reuse of that uncertain session. Freshness checks,
refreshes, and warm graph building share one request deadline. An incomplete
inventory walk or unreadable source is reported as unverified rather than deleted
or fresh. Default context-cache requests still validate the captured scope; detecting
new files requires explicit refresh or `refresh_on_stale`, and stats disclose this
with `response_cache_added_file_detection = false`.

Persisted session maps, captured snapshots, prepared decisions, and their root/scope metadata carry a
separate machine HMAC. Modified or unsigned legacy session products are refused
before disk-loaded parser evidence is reused. Run `tg session refresh ID ROOT` to
derive and sign a fresh bounded map; an unauthenticated session cannot select a
different root or increase the default scan budget during that rebuild. If the
machine signing key is unavailable, persisted session reuse is refused with
refresh guidance; ordinary queries can still parse fresh sources.
Session payload reads are confined regular-file reads capped at 64 MiB. Linked,
non-object, invalid, or excessively nested JSON is refused before authentication;
explicit refresh reconstructs bounded state from sources.

## Inspect before clearing

Use `tg doctor --json` to inspect installation and local diagnostic information, and `tg freshness . --json` to check whether caches or sessions are out of date (`stale_count` tracks stale map/cache entries, `stale_session_count` tracks stale sessions under `.tensor-grep/sessions/`, `unified_cache_stale` flags an out-of-date `.tg_cache/manifest_v1.json`, `stale_views` lists each stale view, and `remediation` provides exact refresh commands whenever corrective action is needed while being omitted when fresh). If you only want to preview a repository map without writing to `.tg_cache/` or touching Git lock files, run `tg codemap . --dry-run` (or `--no-write`). On Windows, stop any active session daemon (`tg session daemon stop <DIR>`) before deleting a disposable directory so an open handle does not block cleanup. For session state, use the session commands rather than browsing into or deleting the store:

```text
tg session list . --json
```

For checkpoints, list the checkpoints associated with a file before any cleanup:

```text
tg checkpoint list ./src/invoice.py --json
```

Checkpoint metadata and snapshots live under `.tensor-grep/checkpoints/`. Deleting that directory removes rollback material. Session state is stored separately under `.tensor-grep/sessions/`; avoid deleting the whole `.tensor-grep/` directory as a cache-clearing shortcut.

## Rebuild a stale search cache

From the project root, use `tg search --index` to explicitly build or refresh the trigram index for that root. For example:

```text
tg search --index -F -n 'KNOWN_TEXT' .
```

Replace `KNOWN_TEXT` with a literal expected in the project. Current builds write trigram indexes under `.tg_cache/index_v1/<hash>.tg_index` (while retaining read compatibility with a legacy root `.tg_index` file) and update them when the recorded file state is stale. Indexed search strips at most one trailing `\n` line terminator (preserving `\r` as genuine line content for CRLF parity with cold native search and `rg`), and format bumps (such as binary `v6 -> v7` and mmap `v2 -> v3`) automatically reject and rebuild older persisted index files without manual cleanup. The query's match result does not determine whether the index is built. To force a full rebuild, first close any running `tg` work that may be using the project, then remove only the index file(s):

**PowerShell:**

```powershell
# Remove current per-corpus trigram index file(s) and/or a legacy root .tg_index:
Get-ChildItem -LiteralPath '.tg_cache/index_v1' -Filter '*.tg_index' -ErrorAction SilentlyContinue | Remove-Item -Force
Remove-Item -LiteralPath '.tg_index' -Force
```

**Bash:**

```bash
rm -f ./.tg_cache/index_v1/*.tg_index ./.tg_index
```

After removal, rerun the explicit `tg search --index` command above. If the problem concerns AST data, inspect and remove only `.tg_cache/ast/project_data_v6.json`; if it concerns the unified manifest or TDAD test graph, remove only `.tg_cache/manifest_v1.json` or `.tg_cache/graph_v1/tdad_tests.sqlite3`. Subsequent commands rebuild each missing view automatically. Do not remove session or checkpoint state to refresh search or graph caches. If you are unsure which path is affected, keep the files and ask your project maintainer before deleting anything.

## Keep state separate

- `.tg_cache/manifest_v1.json` records the HMAC-signed unified cross-view cache manifest (invalidated and rebuilt on mismatch).
- `.tg_cache/index_v1/*.tg_index` (and legacy `.tg_index`) narrows candidates for eligible repeated text searches.
- `.tg_cache/ast/` stores parsed project data for AST workflows.
- `.tg_cache/symbols_v1/` stores rebuildable whole-file symbol products and generation metadata.
- `.tg_cache/graph_v1/tdad_tests.sqlite3` stores the rebuildable TDAD source-to-test graph for `tg diff-impact` and `tg prepare`.
- `.tensor-grep/sessions/` stores session snapshots and metadata.
- `.tensor-grep/checkpoints/` stores file contents for rollback.
- A daemon can also hold response data in memory while it runs.

These stores have different lifetimes and consequences. See [architecture](../architecture.md) for their roles, [session daemon protocol](../session_daemon_protocol.md) for session behavior, and the [contracts](../CONTRACTS.md) for canonical state guarantees.
