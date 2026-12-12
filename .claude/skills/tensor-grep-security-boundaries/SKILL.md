---
name: tensor-grep-security-boundaries
description: Apply tensor-grep security boundaries for cache HMACs, owner-only keys, path confinement, loopback IPC, validation containment, and supply-chain downloads.
---

# Security and trust boundaries

Read [SECURITY.md](../../../SECURITY.md), [contracts](../../../docs/CONTRACTS.md),
and [cache management](../../../docs/runbooks/cache-management.md) before changing
code that touches local state, keys, subprocesses, IPC, installers, or MCP paths.

## Local state and cryptographic keys

- Authenticate rebuildable native and AST caches (`.tg_cache/index_v1/*.tg_index`,
  `SWHForest` `SWHF2` indexes, `.tg_cache/manifest_v1.json`, `.tg_cache/symbols_v1/`,
  `.tg_cache/ast/project_data_v6.json`, and persisted sessions) with the per-user
  OS-CSPRNG `machine_key` stored in user state, never inside a checkout.
- Create key files atomically with owner-only permissions (`0600` on Unix via
  `publish_atomic_new_owner_only`; handle-bound owner-only DACLs on Windows via
  `windows_publication.open_temporary` and `rename_open`).
- On Unix/NFS, serialize permissive-key rotation through a writable regular lockfile
  opened with `openat(..., O_WRONLY | O_CREAT | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0o600)`
  after verifying regular-file type, UID, and `0600` mode via `fstat`. Never `flock`
  a read-only directory descriptor.
- Preserve un-resolved paths before no-follow checks, read signing and HMAC keys
  through bounded no-follow regular-file readers, reject 0-byte empty keys, decode
  HMAC hex digests as strict lowercase 64-hex, and verify exclusively in constant
  time (`hmac::Mac::verify_slice` in Rust; `hmac.compare_digest` in Python).

## Path confinement and loopback IPC

- Refuse leaf symlinks, parent swaps, and Windows junctions/reparse points under
  confined roots (`src/tensor_grep/io/confined.py`, `rust_core/src/safe_write.rs`).
- Never fall back to bare current-working-directory lookups for configs, wrappers,
  or model assets (for example `vocab.txt` or unconfined `sgconfig.yml`).
- Authenticate the experimental resident AST worker (`TG_RESIDENT_AST=1`) over
  loopback TCP with a per-worker OS-CSPRNG bearer token published atomically at
  `0600`, enforce a cumulative 15s whole-frame deadline, cap request frames (64 KiB)
  and response bodies (16 MiB) with truncation checks, and confine discovered and
  cached paths inside the canonical project root. See
  [resident worker runbook](../../../docs/runbooks/resident-worker.md).

## Subprocess containment and supply-chain transport

- Contain native apply validation children in a process group (`setsid` / `killpg`
  plus Linux `PR_SET_PDEATHSIG`) on Unix and a `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`
  Job Object on Windows (allowing breakaway only for explicit leading updater or
  daemon-start commands).
- Enforce `https://`, an explicit TLS 1.2+ floor (never `-bor` in PowerShell, which
  preserves TLS 1.0/1.1), per-hop redirect scheme/host validation, cumulative
  deadlines, and SHA-256 checksum verification across installers and LSP downloads.
- Validate archive members before extraction, separate root-relative TAR hardlinks
  from parent-relative symlinks, and cap cumulative decompressed bytes including
  link-as-copy chains. See [optional runtime security](../../../docs/optional-runtime-security.md).
- Include both a valid positive control and the intended refusal reason in security
  tests, and require an independent adversarial review before merging security changes.
