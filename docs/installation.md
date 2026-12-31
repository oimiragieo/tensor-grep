# Installation

As of 2026-12-12 (`v2.1.12`), the live install channels described here are PyPI, GitHub Release binaries, and the install scripts that download those binaries. npm, Homebrew, and Winget manifests are present in the repository, but those packages are not published to their registries. Check the [support matrix](SUPPORT_MATRIX.md) for tested platforms and versions.

## Recommended channel by use case

| Use case | Install method |
|---|---|
| Use `tg` from a managed native command with an isolated Python environment | Install script |
| Use Python directly or pin the package in a Python environment | PyPI with `pip` or `uv` |
| Manage a binary yourself | GitHub Release asset |

The managed install script is the simplest choice for most individual users. It installs a native CPU front door where a matching release asset is available and manages Python support files separately. The default published native asset profile is CPU. GPU assets require a separate gated build profile and are not the default install.

## Install with the managed script

**Windows PowerShell:**

```powershell
irm https://github.com/oimiragieo/tensor-grep/releases/latest/download/install.ps1 | iex
```

**Linux or macOS Bash:**

```bash
curl -LsSf https://github.com/oimiragieo/tensor-grep/releases/latest/download/install.sh | bash
```

The commands above run the install script attached to the newest release and install the newest version. To install one version, name it: `$env:TENSOR_GREP_VERSION = '2.1.36'` before the command in PowerShell, or `| TENSOR_GREP_VERSION=2.1.36 bash` at its end in Bash. To pin the script as well, replace `latest/download` with `download/v2.1.36`; releases before `v2.1.35` have no attached scripts.

Starting in `v2.1.12`, the installers (`install.ps1`, `install.sh`, and `npm/install.js`) enforce `https://` with an explicit TLS 1.2+ floor and validate every redirect hop's scheme and host before following it. They compare downloaded bytes with the release's `CHECKSUMS.txt` (failing closed on a missing or mismatched SHA-256 digest) and print an explicit warning when `cosign` is not installed so you know Sigstore verification did not run automatically. `CHECKSUMS.txt` checks consistency with that manifest; for independent Sigstore/Cosign or SLSA attestation verification (including air-gapped environments), follow [SECURITY.md](https://github.com/oimiragieo/tensor-grep/blob/main/SECURITY.md#supply-chain--air-gapped-verification-guide).

Managed scripts select uv `0.13.4` and verify each platform archive against the SHA-256
manifest in `scripts/uv_checksums.json`. Only the binary from that verified archive is executed; a PATH executable is not reused. This refresh removes affected bundled CA trust; existing
pip/uv users should follow the [Python security team's upgrade instructions](https://discuss.python.org/t/information-for-python-users-regarding-emudhra-emsign-ca-certificate-security-incident/109576).
The installer keeps this bootstrap binary in its temporary directory and removes it when installation exits; it does not install a separate `uv` or `uvx` command in `~/.local/bin`.

When reinstalling or upgrading into `~/.tensor-grep`, `install.sh` and `install.ps1` replace only the managed `.venv` and `bin` subdirectories inside `~/.tensor-grep` and preserve persistent user data such as `keys/`, `models/`, `runtimes/`, and custom subdirectories in place (including on rollback). On Windows, from v2.1.37, `install.ps1` also removes `runtime-selection.json` when it commits the new installation, so that `tg` runs the version just installed even after `tg update`. If a run fails before it commits, the previous selection stays in force; a run that fails after that (for example while `tg mcp` is open) leaves the new version active.

## Install the Python package

Install from PyPI with either `pip` or `uv`:

```text
python -m pip install tensor-grep
```

Or run the package with `uvx`:

```text
uvx tensor-grep --version
```

To pin an exact version, replace `X.Y.Z` with the version you selected:

```text
uvx --from 'tensor-grep==X.Y.Z' tg --version
```

Basic Python installation does not require a GPU, dense model, CUDA, or an API key. Optional dense search dependencies belong to the [experimental feature setup](EXPERIMENTAL.md).

Python users can add `tensor-grep[scan]` for structural patterns and rules that use
the ast-grep command, or `tensor-grep[ast]` for the optional tree-sitter language
parsers used by code analysis. These are separate from GPU and dense-model dependencies.
For example:

```text
python -m pip install "tensor-grep[ast,scan]"
```

The managed install script and Python package paths both support `tg update` (alias `tg upgrade`) starting in `v2.1.6+` on macOS/Linux and `v2.1.9+` on Windows managed installs. If you are upgrading from an older managed install (`v2.1.5` or earlier on macOS/Linux, or `v2.1.8` or earlier on Windows managed installs where the older native launcher's Job Object blocked detached activation), run the install script above once; future `tg update` runs will then work natively. If you installed a raw release binary directly, replace it manually or switch to the managed script or `pip`/`uv`.

## Install a release binary directly

Download the CPU asset for your system from [GitHub Releases](https://github.com/oimiragieo/tensor-grep/releases):

- Windows x64: `tg-windows-amd64-cpu.exe`
- Linux x64: `tg-linux-amd64-cpu`
- Linux ARM64 (`linux-arm64`): check [GitHub Releases](https://github.com/oimiragieo/tensor-grep/releases) or install via `python -m pip install tensor-grep` (Python 3.11+)
- macOS x64: `tg-macos-amd64-cpu`
- macOS Apple Silicon (`macos-arm64`): install via `python -m pip install tensor-grep` (or build from source; see [support matrix](SUPPORT_MATRIX.md))

If you are upgrading from `v1.x`, see [Upgrading (v1.x to v2.0)](migration-v2.md) for human-first plain-text defaults, `tg --help` vs `tg --help-all`, `mcp>=2.0.0`, and `typer>=0.26` compatibility notes.

Place it in a directory on your `PATH`, then verify it against that release's `CHECKSUMS.txt`. This route does not install the managed Python sidecar. Some Python-backed commands therefore need a Python package installation or an explicitly configured sidecar environment.

## Verify the installation

Open a new terminal and run:

```text
tg --version
tg --help
tg search -F 'ERROR' .
tg update
```

Use `tg --help` for commands and `tg COMMAND --help` for options. On `v2.1.9+` managed installs, `tg update` verifies your version and returns in a few seconds when you are already up to date (or stages and activates a newer version automatically when one is released). See [CLI environment settings](cli_environment.md) for launcher, sidecar, and feature overrides.

The third command (`tg search -F 'ERROR' .`) searches the current directory for the literal word `ERROR`. It returns exit code `1` (no matches) if your files do not contain that word; that is a valid search result, not an error.

If `tg` is not found, open a new terminal so it reads updated `PATH` settings. On Windows, check which command will run:

```powershell
where.exe tg
Get-Command tg -All
tg doctor --fast --json
```

`--fast` skips slow external LSP and PyPI network probes so local diagnostics return quickly. When you run full `tg doctor --json`, every entry in `lsp_provider_items` reports its `health` status and condenses any unavailable optional LSP runtime error (such as a Windows ACL `WinError 5` or missing MSBuild `-32603`) into a bounded single-line summary alongside a provenance-aware reinstall hint. If more than one launcher appears, the first one on `PATH` wins — note that on Windows, **Machine `PATH` always precedes User `PATH`**, so an older pip-installed `Scripts\tg.exe` in Machine `PATH` will shadow `%USERPROFILE%\.tensor-grep\bin\tg.exe` in `cmd` and `pwsh -NoProfile` until uninstalled or moved. Follow the install script's diagnostics before removing old launchers. If `tg doctor` reports `installation_health: "managed_launcher_broken"` or `tg --version` reports `selector ACL is untrusted`, inspect the named `runtime-selection.json` path and owner/ACL details in the error message, then reset inherited/foreign write ACEs or reinstall the managed launcher.

For a source checkout, `tg doctor PATH --json` inspects that checkout's `.venv` metadata without executing its interpreter. A `stale_editable` diagnosis includes the refresh command `uv run --refresh-package tensor-grep tg --version`; run it from that checkout, then use its environment interpreter for checkout scripts. Unrelated or ambiguous environments are reported separately.

Run `tg dogfood --features --json` for packaged feature checks on disposable fixtures.
`tg dogfood --all --json` combines these with readiness checks; the default remains readiness.
`--features` and `--all` are mutually exclusive. Outside a tensor-grep source checkout,
the readiness portion performs installed-package self-checks and marks the repository-only
readiness checks as skipped. Use `--root PATH_TO_TENSOR_GREP_CHECKOUT` to run those checks;
inspect the selected checks and skips before interpreting a passing verdict.

Set `TG_BIN` to choose an executable explicitly, and `TG_SIDECAR_PYTHON` when testing a
specific native sidecar. The report records tested artifact identity and refuses version
mismatches before running feature checks.

## What the install provides

Managed native installs use the native binary as the command front door and may invoke a managed Python sidecar for Python-backed commands. PyPI installs begin through the Python command. These are different entry points; [architecture](architecture.md) describes the split and [routing policy](routing_policy.md) describes text-search engine selection.

The release's normal native asset profile is CPU. GPU execution is experimental and requires the appropriate opt-in build and compatible hardware and drivers. A platform-specific CI build or manifest does not mean that the install will use a GPU. See [experimental features](EXPERIMENTAL.md) and the [GPU troubleshooting runbook](runbooks/gpu-troubleshooting.md).

[ripgrep](https://github.com/BurntSushi/ripgrep#installation) (`rg`) is not included. Basic text search works without it, but some search options, such as `-l` and `--hidden`, stop with a message until it is installed. The install scripts say so when they do not find it.

## Optional Language Servers (LSP)

Out of the box, `tg` works with zero external language servers: the 10 parser-backed languages (`python`, `javascript`, `typescript`, `rust`, `go`, `java`, `php`, `csharp`, `c`, `cpp`) use built-in **tree-sitter** parsing (`tree-sitter fallback`), and the 3 non-parser languages (`kotlin`, `swift`, `lua`) use `text/regex fallback` (queries that match files across both categories report mixed `tree-sitter/text fallback`). Optional Language Server Protocol (LSP) providers enrich cross-file symbol resolution across four provisioning categories:

- **4 Node-managed LSPs (auto-installed):** `install.ps1`, `install.sh`, and `tg lsp-setup` install `python`, `javascript`, `typescript`, and `php` automatically.
- **4 system/`PATH`-discovered LSPs:** `c`, `cpp`, `java`, and `lua` are used automatically when `clangd`, `jdtls`, or `lua-language-server` is available on `PATH`. A server installed inside the repository being inspected, for example in its own `.venv` or `node_modules`, is not used, and pyright no longer finds a repository `.venv` through `PATH`. This is not a sandbox for hostile code: a `rust-toolchain` file in a deeper folder, such as a member crate, can replace `cargo`, and some servers run repository code by design (rust-analyzer runs build scripts and proc macros, and the TypeScript server uses the project's own `typescript`). See [CONTRACTS.md](CONTRACTS.md).
- **3 toolchain-coupled LSPs (opt-in):** `rust`, `go`, and `csharp` are opt-in via `tg lsp-setup --include-toolchain-providers` so default installs stay lightweight and never mutate external developer toolchains.
- **2 external OS/SDK LSPs (auto-detected):** `kotlin` and `swift` are used automatically whenever `kotlin-lsp` or `sourcekit-lsp` is already on `PATH` (or via Xcode `xcrun` on macOS).

### How you know which LSPs are installed

1. **Right after install:** `install.ps1` and `install.sh` print a short readiness summary (for example, `Managed external LSPs ready: 10/13 (...)`) and a next-step hint if optional toolchain LSPs are missing. You can also run `tg lsp-setup` (or `tg lsp-setup --json`) at any time to inspect the `summary` block (`command_source` and `remediation` per provider).
2. **While navigating code:** When you run `tg defs`, `tg refs`, `tg callers`, `tg blast-radius`, or `tg prepare` on a language whose optional LSP is not installed, `tg` still answers immediately using its built-in fallback and appends a single non-blocking `Hint:` line (or human-readable `"lsp_hint"` string in `--json` output) telling you the exact command to enable semantic LSP for that language. Once the LSP is installed, the hint disappears automatically.
3. **Full health check (`tg doctor --with-lsp`):** Run `tg doctor . --with-lsp --json` to inspect live health, executable paths, and exact diagnostics for all 13 LSPs. For example, if `rustup` placed a `rust-analyzer` proxy shim on `PATH` without installing the `rust-analyzer` component for your active Rust toolchain, `tg doctor . --with-lsp --json` reports structured diagnostics on the `rust` entry rather than a generic "not found" error:

   ```json
   {
     "available": false,
     "command_source": "rustup_proxy_missing_component",
     "lsp_missing_component_remediation": "Run 'rustup component add rust-analyzer' or 'tg lsp-setup --include-toolchain-providers'.",
     "not_lsp_proof_reason": "Rustup proxy lacks the 'rust-analyzer' component for the active toolchain. Run 'rustup component add rust-analyzer' or 'tg lsp-setup --include-toolchain-providers'."
   }
   ```

   Running either `rustup component add rust-analyzer` or `tg lsp-setup --include-toolchain-providers` resolves the missing component without altering your other toolchains.

## Channels not yet published

These source manifests are not live registry packages:

- npm/`npx`: the repository contains an npm wrapper, but `tensor-grep` is not published to the npm registry.
- Homebrew: the formula is present in the repository, but no published tap is available.
- Winget: a manifest is present in the repository, but it has not been submitted to the public Winget package index.

Use PyPI, GitHub Releases, or the install scripts until those channels are published. The existence of a manifest does not make its registry install command available.

## Maintainer publishing details

Release maintainers can use [package manager publishing](package_manager_publish.md) for manifest validation and release steps. See the [release checklist](RELEASE_CHECKLIST.md) for the broader release process. Users installing `tg` do not need to follow those procedures.
