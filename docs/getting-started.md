# Getting started

This guide gets you from installation to a first search, then shows which command fits common code tasks. It uses a tiny project you create yourself, so you do not need a particular repository or an API key.

## Words used in this guide

- A **terminal** is a text window where you type commands. PowerShell is the usual terminal on Windows; Terminal on macOS and a shell such as Bash on Linux serve the same role.
- A **current directory** is the folder a terminal uses when a command names a relative path such as `./logs`. `.` means the current folder.
- A **path** names a file or folder. `./logs` means the `logs` folder under the current directory.
- A **pattern** is the text or expression to look for. Quote it so the shell passes it as one argument.
- A **literal** pattern means “these exact characters.” A **regular expression** (regex) gives characters special pattern meanings.
- A **line number** identifies a line within a file. It is useful when you open a search result in an editor.
- A **read-only search** reports matches and leaves the searched files unchanged.

## How `tensor-grep` works (4 layers at a glance)

Think of `tg` as four progressive layers built into one local command-line tool:

1. **Text & ranked search (`tg search`, `tg find`):** Fast literal/regex search over logs and source files, optional warm trigram indexing (`tg search --index`), local hybrid BM25+RRF keyword ranking (`tg find --hybrid`), and semantic search (`tg search --semantic`, which automatically discloses a hybrid/BM25 fallback when no dense embedding model is installed).
2. **Structural code search (`tg run`, `tg scan`):** Parses source code into an Abstract Syntax Tree (AST) so you can match code shapes like `print($VALUE)` or run security/lint rulesets without fragile regexes. On large Windows repositories, `tg` automatically batches file lists to stay within OS command-line limits.
3. **Code understanding & impact (`tg orient`, `tg defs`, `tg callers`, `tg blast-radius`, `tg diff-impact`, `tg codemap`):** Maps central files, traces who calls a symbol, previews a code map without writing files (`tg codemap --dry-run` / `--no-write`), and measures which callers and tests your Git diff affects.
4. **Safe edits & AI integration (`tg prepare`, `tg checkpoint`, `tg session`, `tg mcp`):** Builds bounded (`<= 4 KB` with `--compact`) edit-readiness capsules, saves per-file rollback checkpoints before edits, caches reusable local sessions, and exposes a 14-tool compact MCP server for coding assistants.

### Mental model: what happens when you run a `tg` command

```mermaid
flowchart LR
  CMD["1. You run a tg command"] --> DOOR["2. Front door (Rust binary or Python CLI)"]
  DOOR --> ROUTER["3. Router picks the best local engine"]
  ROUTER --> CACHE["4. Verifies & reuses .tg_cache/ (HMAC-checked)"]
  CACHE --> OUT["5. Returns plain text, --json, or --json --compact"]
```

- **Read-only by default:** `tg search`, `tg find`, `tg run`, `tg scan`, `tg orient`, `tg defs`, `tg callers`, `tg blast-radius`, `tg prepare`, `tg diff-impact`, and `tg file-api` never edit your source files.
- **Explicit writes only:** `tg` modifies source files only when you explicitly request an edit or rollback (`tg run --rewrite ... --apply` or `tg checkpoint undo`). Local speed-up caches stay neatly inside `.tg_cache/` (with an auto-created `.tg_cache/.gitignore` so `git status` stays clean).
- **Honest about limits:** Whenever a scan hits a file cap, deadline, unreadable directory, or missing optional tool (such as an external LSP or dense model), `tg` discloses it in the output instead of silently pretending the answer is complete.

## Install and check the command

Follow [installation](installation.md) to install `tg`. In a new terminal, run:

```text
tg --version
tg --help
```

The first command prints the installed version. The second shows the **12 core workflow commands** (`search`, `find`, `run`, `scan`, `orient`, `defs`, `callers`, `blast-radius`, `prepare`, `diff-impact`, `checkpoint`, `mcp`). Run `tg --help-all` when you want to see every command in the full catalog. Python package installs and managed native installs can expose different implementation paths; [architecture](architecture.md) explains that distinction.

Most planning and orientation commands (`tg orient`, `tg prepare`, `tg edit-plan`) default to concise human-readable plain text; add `--json` when a script needs structured output, or `--json --compact` for a bounded `<= 4,000`-byte JSON payload.

## Create a small practice project

Choose a temporary folder outside any important project. Create this layout and save the shown text in each file:

```text
practice/
  logs/app.log
  src/invoice.py
```

`logs/app.log`:

```text
INFO application started
ERROR invoice total is missing
INFO application stopped
```

`src/invoice.py`:

```python
def invoice_total(amount, tax):
    return amount + tax


print(invoice_total(100, 5))
```

Open a terminal in `practice`. The examples below use paths relative to that folder.

## Search a sample log

Search for the exact word `ERROR`:

```text
tg search -F -n 'ERROR' ./logs
```

You should see `app.log`, line `2`, and `ERROR invoice total is missing`. `-F` asks for a fixed (literal) string; `-n` includes line numbers. Search does not edit the log.

This command also asks for a stable path-oriented output format:

```text
tg search --format rg --sort path -F -n 'ERROR' ./logs
```

To check a missing word, run:

```text
tg search -F 'NOT_PRESENT' ./logs
```

For the documented text-search contract, exit code `0` means matches were found, `1` means no match, and `2` indicates an error or incomplete result. Other commands may use different exit codes. In PowerShell, `$LASTEXITCODE` contains the most recent native command's exit code; read it before running another command.

## Search with a regular expression or file type

Without `-F`, the search pattern is treated as a regex. For example, `ERROR|WARN` matches either word:

```text
tg search -n 'ERROR|WARN' ./logs
```

The quotes keep the pattern together when it contains spaces or punctuation. In PowerShell, single quotes also prevent `$` in a regex from being expanded as a variable. To search only Python files, use the file-type filter:

```text
tg search -t py 'def invoice_total' ./src
```

On Windows, files often use `\r\n` (CRLF) line endings, so use `\r?\n` instead of bare `\n` in `-U` (`--multiline`) regexes:

```text
tg search -U 'def invoice_total.*:\r?\n\s+return' ./src
```

Use [the text-search reference](harness_api.md) for supported flags and output formats. `tg` supports a validated subset of ripgrep behavior; for the full ripgrep feature set, use `rg` directly.

### Speed up repeated searches or search by meaning

- **Warm trigram index (`--index`):** For repeated text searches on the same repository, add `--index` (`tg search --index -F -n 'ERROR' ./logs`). `tg` builds or reuses a local trigram index under `.tg_cache/index_v1/`. If a query cannot use the index (for example on an unindexed Python fallback path), `tg` explicitly discloses the fallback on `stderr` rather than pretending the index accelerated it.
- **Semantic search with honest fallback (`--semantic`):** Run `tg search --semantic 'invoice tax total' ./src` to search by meaning. When optional dense embedding models are not installed, `tg` automatically falls back to local hybrid/BM25 ranking and discloses the fallback route instead of failing silently.

## Search code structure

Text search finds characters. Structural search parses code and can match a shape such as “a call whose callee is `print`,” regardless of the argument expression. An **abstract syntax tree (AST)** is the parser's tree-shaped representation of code.

Try the supported AST search slice:

If you installed the Python package, first add its structural-search dependency:

```text
python -m pip install "tensor-grep[ast,scan]"
```

This installs the ast-grep command used by the Python path for patterns with named
wildcards, plus optional language parsers for the code-analysis tasks later in this guide.
The native binary supports the following structural-search example directly.

```text
tg run -p 'print($VALUE)' --lang python ./src
```

`$VALUE` is a named wildcard: it stands for an expression in the call. The output should identify the `print(invoice_total(100, 5))` call. This is a useful validated slice of structural search, not a replacement for every feature in ast-grep. Parser support and configuration affect which files can be analyzed. See the [harness API](harness_api.md) for command output details.

## Choose a next task

| If you need to… | Start with… | What it gives you |
|---|---|---|
| Find text in a file tree | `tg search` | Matching lines, paths, and optional line numbers |
| Find a code shape | `tg run` | Structural matches using a supported language parser |
| Get a quick map of likely central files | `tg orient ./src --max-tokens 1000 --json` | A bounded orientation result; its ranking is a heuristic |
| Inspect one file's public signatures | `tg file-api ./src/invoice.py --json` | Function, class, and TypeScript `interface`/`type`/`enum` signatures without reading file bodies |
| Follow a symbol or its callers | `tg callers ./src invoice_total --json --detail compact` | Call sites and affected tests; `--detail compact` omits verbose diagnostics while keeping completeness flags |
| Gather files relevant to a task | `tg context ./src 'calculate an invoice total' --max-tokens 1000 --json` | A bounded context result based on local project data |
| Get a compact edit plan under 4 KB | `tg edit-plan ./src 'add invoice tax field' --json --compact` | A compact JSON plan guaranteed to stay within 4,000 bytes while keeping key safety fields |
| Search by keywords and relevance | `tg find --hybrid 'invoice total' ./src --json` | Local-first keyword + relevance ranking (`SQLite FTS5` + RRF) with no API key or GPU |
| Prepare an edit investigation | `tg prepare ./src 'add invoice tax field' --json` | Suggested target and supporting context for review, not approval to edit |
| Check your local installation | `tg doctor . --fast --json` | Fast launcher, backend, and environment health report without slow network or LSP probes |
| Measure blast radius of your git diff | `tg diff-impact --json` | Modified symbols, affected callers/tests, KG-AST risk score, and a minimal change slice (add `--path DIR` for another repo) |
| Preview a repo code map without writing files | `tg codemap . --dry-run` | Prints the generated map and skips `.tg_cache/` writes and Git optional locks (`--no-write` is an alias) |
| Check whether caches or sessions are stale | `tg freshness . --json` | Reports `stale_count`, `stale_session_count`, `unified_cache_stale`, `stale_views`, and conditional `remediation` commands |

If a literal pattern starts with `-` (for example `--compact`), place `--` before the pattern so `tg search` does not treat it as a flag: in Bash/zsh use `tg search -F -- '--compact' ./src`, in PowerShell 7 quote `'--'` (`tg search -F '--' '--compact' ./src`), and in `cmd.exe` use double quotes (`tg search -F -- "--compact" ./src`).

**JSON** is a text format for structured data. The `--json` options make results easier for programs to read; a person can still inspect them. A **context capsule** is a bounded package of selected files and metadata for a task. Limits such as `--max-tokens` constrain output size, not correctness. Caller and impact reports may be partial when a scan reaches its configured bounds; inspect their completeness fields before treating missing results as proof.

## Investigate a change step by step

When you are asked to fix a bug or add a small feature in an unfamiliar folder, follow this four-step read-only loop before editing any code:

1. **Get your bearings without reading every file.**

   ```text
   tg orient ./src --json --compact
   tg file-api ./src/invoice.py --json
   ```

   `tg orient --compact` returns a bounded JSON summary (`<= 4,000` bytes) of central files and entry points. `tg file-api` shows only function and class signatures (`invoice_total(amount, tax)`) so you can scan an unfamiliar module without loading its full body.

2. **Trace who calls the symbol you plan to change.**

   ```text
   tg defs ./src invoice_total --json --detail compact
   tg callers ./src invoice_total --json --detail compact
   ```

   Symbol commands always take the **path first**, then the **symbol name**. Always check `result_incomplete` and `output_limit` before treating an empty caller list as proof that a symbol is unused. `tg defs`, `tg refs`, `tg callers`, `tg blast-radius`, and `tg prepare` use built-in `tree-sitter fallback` for parser-backed languages, `text/regex fallback` for non-parser languages such as `kotlin`, `swift`, and `lua`, or mixed `tree-sitter/text fallback` when a query matches files across both (for example Go + Kotlin, without hinting unrelated files), automatically and display a non-blocking `Hint:` (or `"lsp_hint"` in `--json` output) when an optional LSP for the queried language is not installed.

3. **Find related code by plain-English keywords and assemble an edit plan.**

   ```text
   tg find --hybrid 'invoice tax total' ./src --json
   tg prepare ./src 'add tax validation to invoice_total' --json
   ```

   `tg find --hybrid` combines local SQLite full-text search with adaptive Reciprocal Rank Fusion (RRF) — no API key or GPU required. `tg prepare` returns a suggested `primary_target`, `next_action`, caller context, and candidate test commands to review before editing.

4. **Review your diff impact before committing.**

   In a Git repository, after making edits, run:

   ```text
   tg diff-impact --json
   ```

   `tg diff-impact` inspects your working-tree diff, maps modified symbols to deduplicated repo-relative `affected_files` and `affected_tests`, and emits a **change slice** (the minimal set of files and symbols linked to the diff) with a SHA-256 `slice_digest` that CI gates can verify with `tg review-bundle verify --require-change-slice`. Pass `--path DIR` to inspect a repository outside your current directory, or a Git revision such as `tg diff-impact HEAD~1 --json`.

## How to read `--json` outputs (green light vs. stop and check)

When you add `--json` (or `--json --compact`) to `tg callers`, `tg prepare`, `tg diff-impact`, or `tg freshness`, you do not need to memorize every field. Check these key safety signals first:

| Field | What it tells you in plain English | Green light | Stop & double-check |
|---|---|---|---|
| `primary_target` (`prepare` / `agent`) | The single file and symbol `tg` thinks is most relevant to your task | Points to the file/function you expected and matches `confidence` | Wrong language or file -> inspect `ambiguity` and narrow your path |
| `ask_user_before_editing` (`prepare` / `agent`) | Whether evidence is strong enough to start editing | `required: false` | `required: true` -> evidence is weak or tied (`tie_requires_confirmation`); read the full source first |
| `result_incomplete` | Whether a deadline, file cap, or unreadable path cut the scan short | `false` (or omitted) | `true` -> check `incomplete_reason` / `scan_limit`; retry on a smaller subtree or raise `--max-repo-files` |
| `output_limit` / `token_budget.primary_truncated` | Whether extra matches were hidden to keep the output short | `primary_truncated: false` and no `OUTPUT LIMITED` banner | `true` or `OUTPUT LIMITED` -> hidden callers/files exist; never treat omitted entries as "zero callers" |
| `context_consistency` | Whether the primary file, rendered snippets, and follow-up reads agree | Consistent (`true` / no mismatch warning) | Mismatch flagged -> read the full source file before editing |
| `lsp_hint` | Whether an optional external language server was missing | Absent (LSP healthy) or informational `tree-sitter fallback` | Non-parser `text/regex fallback` on complex code -> verify manually or install the hinted LSP |
| `validation_commands` | Candidate test/lint commands detected from real project markers (`package.json`, `pyproject.toml`) | Matches your repo's real test runner | Empty (`[]`) or mismatched language -> run the test suite you know covers your change |
| `slice_digest` (`diff-impact`) | Deterministic SHA-256 fingerprint of your diff's affected files and symbols | Present on a clean/expected diff | Unexpected files in `affected_files` -> review cross-file callers before opening a PR |
| `remediation` (`freshness`) | Exact refresh command when local caches or sessions are stale | Omitted (caches and sessions are fresh) | Present -> run the printed command (for example `tg prepare` or `tg session refresh`) |

## Day-1 analyst cheat sheet (by ticket type)

| Ticket or daily task | Copyable workflow |
|---|---|
| **Triage an error in logs** | `tg search -F -n 'ERROR' ./logs` (add `--format rg --sort path` for stable ordering) |
| **Find where a feature lives in a new repo** | `tg orient ./src --json --compact` then `tg find --hybrid 'invoice tax' ./src --json` |
| **Skim a large file's public API** | `tg file-api ./src/invoice.py --json` |
| **Check who calls a function before changing it** | `tg defs ./src invoice_total --json --detail compact` then `tg callers ./src invoice_total --json --detail compact` |
| **Estimate blast radius of changing a shared symbol** | `tg blast-radius ./src invoice_total --json --detail compact` |
| **Assemble a ticket context packet (< 4 KB)** | `tg prepare ./src 'add tax validation' --json --compact` |
| **Verify what your Git changes impact before PR** | `tg diff-impact --json` (or `tg diff-impact HEAD~1 --json`) |
| **Protect a file before trying a risky edit** | `tg checkpoint create ./src/invoice.py --label 'before-fix' --json` (restore with `tg checkpoint undo ID ./src/invoice.py --json`) |
| **Check if your local `tg` setup or caches have issues** | `tg doctor . --fast --json` and `tg freshness . --json` |

## Safety, privacy, and security in plain English

`tg` is designed to work safely on private and enterprise repositories out of the box:

- **Zero telemetry and local-first:** Core search, indexing, symbol graphs, sessions, and checkpoints run 100% on your machine with zero phone-home telemetry and no API keys. Outbound network calls happen only when you explicitly invoke an installer/updater (`install.ps1`, `install.sh`, `tg update`), opt-in downloads (`tg install-dense`, `tg lsp-setup`), or `--grounding registry`.
- **Tamper-evident local caches (`v2.1.12`):** `tg` automatically generates a per-user secret `machine_key` in your OS account's private state folder (owner-only permissions: `0600` on macOS/Linux, owner-only Windows DACL — never stored inside your Git repo). Native trigram indexes, `SWHForest` (`SWHF2`) AST caches, the unified `.tg_cache/manifest_v1.json`, symbol caches, `.tg_cache/ast/project_data_v6.json`, and sessions are verified with HMAC-SHA256 before reuse. If a cache file is corrupted or modified by another tool, `tg` refuses the bad cache and rebuilds safely from source.
- **Symlink & path confinement:** File walks and MCP tools refuse to follow symlinks or Windows directory junctions outside your authorized workspace root.
- **Safe process cleanup:** When running rewrite validation commands (`--lint-cmd` / `--test-cmd`) or bounded MCP batch workers, `tg` isolates child processes (process groups on Linux/macOS, Job Objects on Windows) so timed-out helper processes do not linger in the background.
- **Verified downloads & optional cryptographic receipts:** Managed installers enforce HTTPS with TLS 1.2+, validate every redirect hop, verify `CHECKSUMS.txt` SHA-256 digests fail-closed, and warn explicitly if `cosign` is not installed. Teams using CI review gates can sign receipts with owner-only Ed25519 keys (`tg evidence keygen` / `tg evidence emit --sign`) and verify them in CI (`tg review-bundle verify --require-trusted --require-change-slice`). See [SECURITY.md](https://github.com/oimiragieo/tensor-grep/blob/main/SECURITY.md) for offline/air-gapped verification.

## Connect an AI assistant (MCP)

If you use an editor or coding assistant that speaks **MCP** (Model Context Protocol), start the local MCP server with:

```text
tg mcp
```

- By default, `tg mcp` exposes **14 compact tools** (9 task-shaped meta-tools such as `tg_explore`, `tg_navigate`, `tg_context`, `tg_impact`, `tg_query`, `tg_rewrite`, and `tg_audit`, plus always-on helpers `tg_mcp_capabilities`, `tg_batch`, `tg_classify_logs`, and `tg_discover_tools`). This keeps the tool catalog small (`< 12 KB`) so assistants spend fewer tokens choosing tools.
- Set `TG_MCP_LEGACY_TOOLS=1` only if an older client expects all 61 individual legacy tool names.
- Use `tg_batch(queries=[...])` to chain multiple read-only step objects in one call (pass steps via `queries`, not `steps`; reference earlier outputs with `$prev.<field>` or `$steps[i].<field>`, and set `return_final_only=True` to return just the final answer):

  ```json
  {
    "queries": [
      {"id": "s1", "kind": "orient", "path": "./src"},
      {"id": "s2", "kind": "defs", "path": "./src", "symbol": "invoice_total"}
    ]
  }
  ```
- On Windows, point stdio MCP clients directly at the native `tg.exe` executable rather than `tg.ps1`. See [automation recipes](harness_cookbook.md) and the [harness API](harness_api.md) for copyable MCP workflows.

## Where `tg` stores local files

As you run commands, `tg` creates two separate directories at your project root:

- **`.tg_cache/` (safe to rebuild):** Holds the unified manifest (`manifest_v1.json`), trigram search indexes (`index_v1/*.tg_index`), AST cache (`ast/`), symbol cache (`symbols_v1/`), and pre-change test graph (`graph_v1/tdad_tests.sqlite3`). `tg` automatically creates `.tg_cache/.gitignore` so clean Git repos stay untracked.
- **`.tensor-grep/` (handle with care):** Stores reusable sessions (`.tensor-grep/sessions/`) and rollback checkpoints (`.tensor-grep/checkpoints/`). Never delete `.tensor-grep/checkpoints/` when clearing search caches.

See [cache management](runbooks/cache-management.md) before deleting any stored state.

## Reuse a session

A **session** stores a snapshot of project context so related requests can reuse it. A session is local state, not a cloud account. Open one from the practice project's root:

```text
tg session open . --json
```

Inspect the returned `root` before continuing. Session storage anchors to a detected
project root, which may be an ancestor containing `.git` or a project manifest.
If that is not the project you intended, stop and move the practice folder outside
that project before opening another session.

Copy the session ID from the output and replace `SESSION_ID` in the next command:

```text
tg session context SESSION_ID . 'calculate an invoice total' --json
tg session refresh SESSION_ID . --json
```

Do not type `SESSION_ID` literally. Refresh asks the session to update its view of project files. You do not need to start a daemon for these examples. See [sessions and the daemon](session_daemon_protocol.md) for lifecycle and storage details.

## Save a checkpoint before an edit

A **checkpoint** is a saved copy used to restore a specific file. It is rollback material, so treat it differently from a disposable cache. Create a checkpoint for only the sample source file:

```text
tg checkpoint create ./src/invoice.py --json
tg checkpoint list ./src/invoice.py --json
```

On Windows, checkpoint creation requires Windows 11 24H2 or Windows Server 2025 with `CreateDirectory2W`. On POSIX, it requires Python support for descriptor-relative file operations, `O_NOFOLLOW`, and `O_DIRECTORY`; unsupported runtimes report an error before writing checkpoint state.

Before changing the file, inspect the create result. Record its `checkpoint_id`, confirm its scope is the sample file, and read the `undo_command` or `undo_argv` it returned. You can also list the checkpoint as shown above. If you are practicing, make a small change to `invoice.py`, then use the exact ID from that creation result:

```text
tg checkpoint undo CHECKPOINT_ID ./src/invoice.py --json
```

Replace `CHECKPOINT_ID` with the returned ID. Undo restores the saved file and may discard edits made after the checkpoint, so confirm the displayed command targets only the intended practice file before running it. The checkpoint ID selects what to restore.

## What to expect from optional features

Core text search works locally and does not require a GPU, API key, or dense model. `tg find`, dense similarity, GPU execution, and the resident AST worker have separate setup and support limits; see [experimental features](EXPERIMENTAL.md). GPU acceleration is opt-in and experimental. `tg calibrate` measures a CPU/GPU crossover for supported builds; it does not build or warm a text index.

If an example fails, first confirm `tg --version`, the current directory, and that the sample files exist. For install channels and platform limits, see [installation](installation.md) and the [support matrix](SUPPORT_MATRIX.md). For caches and saved project state, see [cache management](runbooks/cache-management.md).

## Check optional language servers (`tg doctor --with-lsp`)

You do **not** need external Language Server Protocol (LSP) tools to use `tg`. Built-in parsing answers symbol queries immediately and always tells you which fallback ran:

- **`tree-sitter fallback`** — used for the 10 parser-backed languages (`python`, `javascript`, `typescript`, `rust`, `go`, `java`, `php`, `csharp`, `c`, `cpp`).
- **`text/regex fallback`** — used for the 3 non-parser languages (`kotlin`, `swift`, `lua`).
- **`tree-sitter/text fallback`** — shown when a single multi-language query matches files across both groups (unrelated files sitting elsewhere in the repo are never hinted).

Use these three commands whenever you want to check or enable optional LSPs:

```text
tg doctor . --fast --json
tg doctor . --with-lsp --json
tg lsp-setup --json
```

How to read the output (structured fields vs navigation hint):

- **`tg doctor . --with-lsp --json`** returns structured diagnostics per language under `lsp_providers.<lang>`, including `available`, `health_status`, `lsp_proof`, `command_source`, `not_lsp_proof_reason`, and (when Rust's `rustup` proxy shim is on `PATH` without the `rust-analyzer` component) `command_source: "rustup_proxy_missing_component"` plus `lsp_missing_component_remediation` (`Run 'rustup component add rust-analyzer' or 'tg lsp-setup --include-toolchain-providers'.`).
- **`tg lsp-setup --json`** returns a structured `summary` with per-provider `command_source` and `remediation`. Pass `--include-toolchain-providers` only when you want `tg` to install opt-in `rust`, `go`, or `csharp` providers.
- **Navigation commands (`tg defs`, `tg refs`, `tg callers`, `tg blast-radius`, `tg prepare`)** emit a single human-readable **`lsp_hint` string** (printed as `Hint: ...` in text mode) rather than nested diagnostic objects. Once the matching LSP is installed and healthy, `lsp_hint` disappears automatically.

## Common issues & quick fixes

| Symptom | Likely cause | What to do |
|---|---|---|
| `tg search` exits with code `1` | No lines matched your pattern (not a crash) | Exit `0` = matches found, `1` = no matches, `2` = error. Check spelling or drop `-F` if using regex |
| PowerShell mangles `print($VALUE)` | Double quotes expand `$VALUE` as an empty PowerShell variable | Wrap AST/regex patterns containing `$` in **single quotes**: `tg run -p 'print($VALUE)' --lang python ./src` |
| Pattern starting with `-` fails | `tg` treats `-foo` as a CLI flag (PowerShell 7 consumes bare `--`, and `cmd.exe` does not strip single quotes) | Put `--` before the pattern: in Bash/zsh use `tg search -F -- '--compact' ./src`; in PowerShell 7 quote `'--'` (`tg search -F '--' '--compact' ./src`); in `cmd.exe` use double quotes (`tg search -F -- "--compact" ./src`) |
| `tg doctor` warns about `launcher_version_mismatch` or an LSP issue | An older `tg.exe` in Windows Machine `PATH` shadows User `PATH`, or an optional LSP runtime has a missing tool/ACL error or component-less `rustup` `rust-analyzer` proxy | Run `where.exe tg` and `tg doctor --fast --json` to locate shadowing launchers (uninstall the old `tg` or move `%USERPROFILE%\.tensor-grep\bin` ahead of it); inspect `lsp_provider_items[].health`, `command_source` (`"rustup_proxy_missing_component"`), `lsp_missing_component_remediation`, and the single-line `last_error` in `tg doctor --with-lsp --json` |
| MCP client hangs or fails on Windows | Client pointed at `tg.ps1` wrapper instead of the executable | Point stdio MCP clients directly at `tg.exe` |
| `tg update` fails with `could not fetch CHECKSUMS.txt` (`<= v2.1.5`) or stays on the old version on Windows (`<= v2.1.8`) | Older launchers hit CPython's EOF socket close (`<= v2.1.5`) or a Windows Job Object that blocked detached activation (`<= v2.1.8`) | Run the one-time tag-pinned `v2.1.12` installer (`raw.githubusercontent.com/.../scripts/install.ps1` or `install.sh`) from [installation](installation.md); future `tg update` runs will self-activate natively |
| Output ends with `Hint: Optional <lang> LSP not installed` (`tree-sitter fallback`, `text/regex fallback`, or `tree-sitter/text fallback`) | `tg` already answered using built-in `tree-sitter fallback` for parser-backed languages (`python`, `javascript`, `typescript`, `rust`, `go`, `java`, `php`, `csharp`, `c`, `cpp`), `text/regex fallback` for non-parser languages (`kotlin`, `swift`, `lua`), or mixed `tree-sitter/text fallback` when a query matches files across both, because the optional Language Server is not installed (or a component-less `rustup` `rust-analyzer` proxy was detected) | Optional: run `rustup component add rust-analyzer` (surfaced as structured `command_source: "rustup_proxy_missing_component"`, `lsp_missing_component_remediation`, and `not_lsp_proof_reason` in `tg doctor --with-lsp --json`, as `command_source` and `remediation` in `tg lsp-setup --json`, and as human-readable remediation text inside navigation `lsp_hint` strings) or `tg lsp-setup --include-toolchain-providers` for Rust/Go/C#, install system/SDK servers (`clangd`, `jdtls`, `lua-language-server`, `kotlin-lsp`, `sourcekit-lsp`) on `PATH`, or run `tg doctor --with-lsp` to inspect all 13 |
| Cache or session looks outdated | Source files changed since last map or session | Run `tg freshness . --json` to inspect `stale_count`, `stale_session_count`, `unified_cache_stale`, `stale_views`, and the built-in `remediation` output (for example, `tg prepare <path> '<query>'` for stale `.tg_cache/manifest_v1.json` or `tg session refresh <session_id> <path>` for stale sessions) |

## Glossary

These short definitions are repeated above where the terms first appear:

- **AST:** a tree-shaped representation produced by parsing source code.
- **Backend:** the engine that performs a search or analysis request.
- **Blast radius:** the set of direct callers, transitive callers, affected files, and related tests that might break if you modify a symbol.
- **Change slice:** the minimal set of files, symbols, and impacted tests connected to a Git diff (identified by a SHA-256 `slice_digest`).
- **Context capsule:** a bounded set of task-relevant files and metadata.
- **Daemon:** an optional background process that can serve repeated session requests.
- **Ed25519 signature:** an asymmetric cryptographic signature used by `tg evidence emit --sign` so a separate verifier (like a CI pipeline) can prove who created a receipt using only a pinned public key.
- **HMAC / `machine_key`:** a local secret key stored in your OS user profile (never in the repository) used to verify that `.tg_cache/` and session files were written by your local `tg` and have not been corrupted or tampered with.
- **Hybrid search:** local retrieval combining keyword full-text matching (SQLite FTS5 / BM25) with Reciprocal Rank Fusion (RRF) and optional dense/1-bit reranking.
- **Index (trigram index):** saved 3-character group search data under `.tg_cache/index_v1/` (or legacy `.tg_index`) used to narrow candidate files for repeated text searches.
- **JSON:** a text format for structured values such as objects, arrays, strings, and numbers.
- **LSP (Language Server Protocol):** an optional external compiler/type-checker server (such as `pyright` or `rust-analyzer`) that enriches cross-file symbol resolution beyond built-in tree-sitter parsing.
- **MCP (Model Context Protocol):** a standard protocol allowing coding assistants to call `tg` search and analysis tools over stdio (`tg mcp`).
- **Parser:** software that reads source text and identifies its code structure.
- **Path confinement:** safety checks ensuring commands and MCP tools stay inside your chosen folder and refuse symlink or Windows junction escapes.
- **Session:** saved project context used by related requests.
- **Sidecar:** a separate managed program that a front door may invoke for a command.
- **Symbol:** a named code element, such as a function, class, or variable.
- **Tree-sitter:** the fast, built-in syntax parser shipped inside `tg` that powers structural search and symbol navigation out of the box without needing external language servers.
- **Validation plan:** the list of suggested test or lint commands `tg prepare` infers from real project markers (such as `pyproject.toml` or `package.json`).
