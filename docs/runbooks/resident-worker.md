# Resident AST Worker Runbook

The Resident AST Worker keeps AST metadata in memory for supported repeated requests. Measure end-to-end latency for the actual workload before assuming an improvement. It communicates via loopback TCP IPC.

## Experimental Status
This feature is currently experimental and must be explicitly opted into by setting:
`TG_RESIDENT_AST=1`

It is not part of the stable default enterprise surface. Treat it as an operator-managed opt-in path until it graduates from [docs/EXPERIMENTAL.md](../EXPERIMENTAL.md).

## Security & Resource Bounds (`v2.1.12`)

- **Loopback authentication:** On startup, the worker generates a fresh OS-CSPRNG bearer token published atomically with owner-only permissions (`0600` on Unix; owner-only DACL on Windows). Every TCP request header must present the matching bearer token, verified in constant time.
- **Wire & time bounds:** Each request enforces a cumulative 15-second whole-frame read deadline, a 64 KiB request frame cap, a 16 MiB response body cap with `body_len` truncation detection, and error-on-partial-stdout checks.
- **Path confinement:** Default `sgconfig.yml` discovery, fresh file scans (no symlink following), and cached candidate paths are confined inside the canonical project root. Cached AST payloads under `.tg_cache/ast/project_data_v6.json` are HMAC-SHA256 authenticated with the per-user `machine_key` and read through bounded no-follow readers.

## Troubleshooting

### 1. IPC Port Conflicts
- **Symptom:** The worker fails to start or claims the port is in use.
- **Diagnosis:** `tg doctor` will report if the TCP port file exists and if the socket is responding.
- **Resolution:**
  - Check `.tg_cache/ast/worker_port.txt` to find the active port.
  - Kill any orphaned worker processes holding that port.

### 2. Authentication or Stale Token / Port Files
- **Symptom:** Client requests are rejected as unauthorized or fail after an unclean shutdown.
- **Diagnosis:** A leftover port/token file under `.tg_cache/ast/` does not match the live worker process or has untrusted file permissions.
- **Resolution:**
  - Stop any active worker cleanly with `tg worker --stop`.
  - Remove the stale `.tg_cache/ast/worker_port.txt` and bearer token file, then start a fresh worker if needed.

### 3. Orphaned Worker Processes
- **Symptom:** High background CPU/memory usage when `tg` is not actively running.
- **Diagnosis:** Look for lingering `tg worker` processes.
- **Resolution:**
  - Try the supported stop path first: `tg worker --stop`
  - Send a termination signal to the orphaned process: `kill <pid>` (Linux/macOS) or `Stop-Process -Id <pid>` (Windows).
  - Delete `.tg_cache/ast/worker_port.txt`.
