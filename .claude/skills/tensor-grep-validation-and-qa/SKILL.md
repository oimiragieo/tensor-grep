---
name: tensor-grep-validation-and-qa
description: Select focused checks, verify installed entry points, and report tensor-grep validation against the exact artifact tested.
---

# Validate a change

Read [CONTRIBUTING.md](../../../CONTRIBUTING.md) and the relevant CI workflow.
Confirm the Python source and compiled extension belong to the intended
environment before running tests.

## Local checks

```text
cargo fmt --manifest-path rust_core/Cargo.toml --all -- --check
cargo clippy --manifest-path rust_core/Cargo.toml --all-targets -- -D warnings
uv run --no-sync ruff check .
uv run --no-sync ruff format --check --preview .
uv run --no-sync mypy src/tensor_grep
uv run --no-sync mypy --platform linux src/tensor_grep   # required when editing Windows/ctypes code on Windows
uv run --no-sync python scripts/file_size_budget.py --report
uv run --no-sync python scripts/bare_call_ratchet.py --report
```

Note: `scripts/file_size_budget.py` also enforces line limits on `rust_core/tests/*.rs`.

After rebuilding the Rust extension (`uv pip install --no-deps --reinstall .`),
ensure no stale `src/tensor_grep/rust_core*.pyd` / `.so` shadows `.venv`
`site-packages` when `pytest` runs with `pythonpath = ["src"]` (copy the newly
built extension into `src/tensor_grep/` or remove the stale copy).

When touching `except Exception` blocks, loop `try/except OSError:` handlers,
PyO3 error formatting, or renaming/moving handler functions, also run:

```text
pytest -q tests/unit/test_handler_dispositions.py tests/unit/test_silent_loss_census_ratchet.py tests/unit/test_extractor_consumer_census.py
```

When touching `subprocess` calls, text decoding, or `_TG_MCP_SERVER_CONTRACT_VERSION`:

- Keep `_TG_MCP_SERVER_CONTRACT_VERSION = "X.Y.Z"` on a single line in `src/tensor_grep/cli/mcp_server.py` and synced in `docs/harness_api.md`.
- Prefer reusing an existing shared subprocess helper (or confined direct file reads) instead of adding a new production `subprocess` callsite, because `test_subprocess_decoding_guard.py` pins the production sink ceiling.
- Regenerate the subprocess policy inventory with `uv run --no-sync python scripts/check_subprocess_decoding.py --write-inventory`.
- Run `uv run --no-sync pytest -q tests/unit/test_subprocess_decoding_guard.py tests/unit/test_mcp_contract_version_docs_are_pinned.py`.

When touching imports in `src/tensor_grep/`, language suffix mappings, or default MCP tool exposure (`TG_MCP_LEGACY_TOOLS`):

- Avoid dynamic `importlib.import_module(variable)` calls in `src/tensor_grep/` (use explicit literal allowlist dispatch) and run `uv run --no-sync pytest -q tests/unit/test_import_edges_baseline.py`.
- Reuse `tensor_grep.core.lang_suffixes.TS_SUFFIXES` instead of duplicating TypeScript suffix literals and run `uv run --no-sync pytest -q tests/unit/test_ts_suffix_single_source.py`.
- Run each newly added or modified pytest module **standalone** (one file per `pytest` invocation) as well as in combined runs so pre-imported modules from an earlier suite cannot hide circular imports.
- When modifying default MCP tools or schemas, run `uv run --no-sync pytest -q tests/unit/test_mcp_compact_parity.py tests/unit/test_mcp_error_sanitization.py tests/unit/test_trust_parity.py tests/unit/test_checkpoint_labels.py tests/unit/test_citations_output.py`.
- When adding file-write helpers or editing CI workflows, run `uv run --no-sync pytest -q tests/unit/test_cli_atomic_writer_ratchet.py tests/unit/test_ci_ripgrep_bootstrap.py` and keep `os.write` routed through existing shared handle-bound helpers (`winsec.write_all`).
- When editing OS-split Rust code (`#[cfg(unix)]` / `#[cfg(windows)]`), verify `#[allow(clippy::too_many_arguments)]` and `pub(crate)` visibility on both OS arms, preserve `std::io::Error` via `downcast` (so `ErrorKind::NotFound` survives first-run creation in an empty `tempdir()`), and avoid calling `serde_json::from_str` directly on raw `TcpStream` reads even inside `#[cfg(test)]` modules (CodeQL flags raw socket deserialization).

In Rust `anyhow` error checks, use `err.is::<T>()` (not `err.chain().any(|c| c.is::<T>())`)
to match `.with_context(|| T(...))` wrappers, and place diagnostic tags after
canonical error prefixes (e.g., `"Rust search failed: [Tag] ..."`) so prefix
assertions keep matching.

Run focused pytest files for the changed behavior with an external process
timeout. On systems providing GNU timeout, for example:

```text
timeout 120 uv run --no-sync pytest -q tests/unit/test_lang_registry.py
```

Use an equivalent bounded process runner on Windows; Windows `timeout.exe`
is a delay utility, not a test timeout wrapper. Do not assume pytest's
`--timeout` option exists unless its plugin is installed.

## Select behavioral evidence

- Routing changes: test the installed CLI as well as direct Python handlers.
- Ranking changes: pin unrelated order and test minimal output budgets.
- State changes: use disposable fixtures for create, refresh, restore, and cleanup.
- Failure handling: assert the intended error, not merely any nonzero exit.
- Concurrency: use bounded synchronization rather than timing assumptions.
- Optional features: test available and unavailable dependencies.

Use CI for broad platform matrices and expensive builds. Record the exact source
SHA or installed artifact version, command, outcome, and limitations. A green
test on one checkout does not validate another checkout or a published wheel.
Make performance claims only from reproducible measurements of the named artifact.

## Windows CI & confinement pitfalls

- **SQLite handles under `share=1`:** Always close test `sqlite3.connect(...)` handles with `contextlib.closing(...)`; never weaken `io/confined.py` `FILE_SHARE_READ` (`share=1`) to work around a Windows `PermissionError`.
- **8.3 short paths (`RUNNER~1`):** Resolve temporary directories with `Path(tmp.name).resolve()` at creation before path-remapping or confinement comparisons on `windows-latest`.
- **CPython 3.12 `lstat` vs `fstat`:** `os.lstat()` reports 64-bit `st_dev` and `ChangeTime` while `os.fstat(fd)` reports 32-bit `st_dev & 0xFFFFFFFF` and `CreationTime`; verify exact 64-bit `FILE_ID_INFO` on the opened handle.
- **Elevated Windows runners & wall-clock jitter:** Stub `process_is_elevated -> False` in non-elevated unit tests, and leave bounded subprocess startup headroom on `windows-latest` wall-clock assertions.
- **CPython `HTTPResponse` EOF socket-close in download loops:** Check `isclosed()` after deadline enforcement and before re-applying per-read socket timeouts; cover downloader changes with an EOF-closing `HTTPResponse` unit test and a live `CHECKSUMS.txt` fetch.
- **Windows `KILL_ON_JOB_CLOSE` + `DenyBreakaway` for detached updaters:** Both `rust_core/src/python_sidecar.rs` (`passthrough_job_breakaway_policy`) and `rust_core/src/managed_runtime_handoff.rs` (`handoff_job_breakaway_policy`) must return `JobBreakawayPolicy::AllowBreakaway` strictly for leading `args.first()` commands that spawn detached helpers (`update`, `upgrade`, `session daemon start` before `--`) — never filter out `-*` tokens naively (`-e update` and `-- update` must remain `DenyBreakaway`).
- **Installer script encoding, PowerShell 5.1 redirects & partial-failure summaries:** Strip any UTF-8 BOM from `scripts/install.ps1` after Windows edits (`test_install_ps1_has_no_utf8_bom_for_iex_compatibility`), enforce explicit TLS 1.2+ without `-bor`, use `[System.Net.HttpWebRequest]` (`AllowAutoRedirect = $false`) for PS 5.1 redirect inspection (since `Invoke-WebRequest -MaximumRedirection 0` leaves `$_.Exception.Response` null), validate with PowerShell AST parsing (and LF-only + `bash -n` on `scripts/install.sh`), and preserve valid `lsp-setup --json` summary rendering even when setup exits nonzero.
- **Win32 `ctypes` cross-platform parity & `.venv` dev extras:** Guard Win32-only `ctypes` helpers (`WinDLL`, `set_last_error`, `get_last_error`) with `if sys.platform != "win32":` and guard Windows-only `ctypes` unit tests with `@pytest.mark.skipif(sys.platform != "win32", ...)`; verify both `mypy --platform linux` and `mypy --platform win32` locally on Windows. Refresh `.venv` with `uv sync --extra dev --extra ast` (not bare `uv sync`, which removes `ruff`, `mypy`, `pytest`, and tree-sitter grammars).
