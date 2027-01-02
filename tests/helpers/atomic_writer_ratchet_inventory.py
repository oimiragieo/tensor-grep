"""Sanctioned and pinned writer populations for ``tests/unit/test_cli_atomic_writer_ratchet.py``."""

from __future__ import annotations

_SANCTIONED_SITES: dict[tuple[str, str, str], str] = {
    ("io/directory_publication.py", "publish_directory_no_replace", "os.rename"): (
        "Windows-only atomic directory rename primitive; Windows refuses any existing "
        "destination entry. POSIX never calls this fallback: Linux/Darwin invoke exclusive "
        "native rename flags and refuse unavailable symbols/filesystems. Actual empty-dir "
        "races have positive and refusal controls, and NUL paths are rejected before native calls."
    ),
    ("symbols_cache_io.py", "_try_cache_lock", "os.open"): (
        "Opens the existing verified regular lock with O_RDWR|O_NOFOLLOW, never creates or "
        "truncates it, validates opened and current identities against the caller's recorded "
        "identity, then acquires only the nonblocking OS advisory lock. No content is written."
    ),
    ("io/confined.py", "publish_confined", "os.open"): (
        "Shared POSIX confined writer primitive: parent descriptor is O_DIRECTORY|O_NOFOLLOW; "
        "the same-directory temporary is O_CREAT|O_EXCL|O_NOFOLLOW with mode 0600. "
        "Bytes are flushed/fsynced before publication relative to the held descriptor."
    ),
    ("io/confined.py", "publish_confined", "os.replace"): (
        "Shared POSIX publication primitive, using held parent dir_fd for both names; "
        "verified parents and the authorized original leaf identity are checked before replace. "
        "Absent destinations use atomic no-clobber link instead. Refusals have positive controls."
    ),
    ("io/confined.py", "_unlink_expected_file_at", "os.rename"): (
        "Quarantines an expected leaf under the already-open parent descriptor, with both names "
        "relative to that same descriptor. The moved entry is checked against its recorded "
        "identity before unlink; a mismatch restores it under the original name. This is the "
        "POSIX unlink identity fallback, and name-based races are not claimed closed."
    ),
    ("dogfood_features.py", "_build_fixture", "Path.write_text"): (
        "Private fixture builder's sole production caller is main, passing repo under its "
        "owned TemporaryDirectory. Fixed fixture leaf names and fixed bytes only; never a "
        "caller-selected project or published artifact. This is an explicit call-chain sanction."
    ),
    ("dogfood_features.py", "main", "Path.write_text"): (
        "Writes fixed SQL sentinel bytes to query.sql inside the TemporaryDirectory opened "
        "in this same function, and passes it only to checks before owned fixture cleanup."
    ),
    ("dogfood_regressions.py", "run_regressions", "Path.write_text"): (
        "Private regression builder's sole production caller passes main's owned "
        "TemporaryDirectory; fixed fixture names and fixed same-mtime-edit sentinels only. "
        "No path points at the selected checkout. Explicit call-chain sanction, not arbitrary temp paths."
    ),
    ("native_frontdoor.py", "_download_native_frontdoor_asset", "os.open"): (
        "TOCTOU fix (H2 deferral closed): claims `destination` exclusively via "
        "O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW BEFORE the streamed download starts, then writes "
        "through that SAME held fd (os.fdopen) for the whole transfer -- urllib.request.urlretrieve "
        "is no longer called, so there is no close-then-reopen-by-name gap for a symlink swap to "
        "win. Same technique as `lsp_provider_setup.py::_download`'s os.open entry below (that one "
        "was the H2 precedent this call now mirrors, rather than the other way around). Refusing "
        "rather than truncating on a pre-existing path is the point. The destination is the "
        "caller's uuid4-suffixed temp path, and the downloaded artifact is still checksum-verified "
        "before os.replace publishes it."
    ),
    ("_index_lock.py", "atomic_write_bytes_anchored", "os.open"): (
        "Defines the shared helper's OWN temp-file creation (O_CREAT|O_EXCL|O_NOFOLLOW, "
        "same-directory temp) -- this IS the primitive other callers are required to route "
        "through, not a caller of it."
    ),
    ("_index_lock.py", "replace_with_retry", "os.replace"): (
        "Defines the shared retry-wrapped publish primitive itself."
    ),
    ("_index_lock.py", "publish_new_lock_file", "os.open"): (
        "Creates a uniquely named TEMP file (O_CREAT|O_EXCL, 0600) beside the lock at an "
        "already-confined internal path (`_lock_path_for(index_path)` / the daemon start-lock "
        "path -- never a caller-selected artifact destination); the lock itself is published "
        "from it with os.link and only the temp is ever unlinked. Used by `_legacy_index_lock` "
        "and the daemon start lock."
    ),
    ("_index_lock.py", "publish_new_lock_file", "os.write"): (
        "Writes the complete pid(+ownership-token) content into the temp file created two "
        "statements above in the same function, before the atomic os.link publish."
    ),
    ("_index_lock.py", "_open_os_lock_file", "os.open"): (
        "POSIX sidecar open uses O_NOFOLLOW and validates a single-link regular inode before "
        "advisory locking; Windows uses no-follow CreateFile handles instead of this os.open arm. "
        "The fixed internal sidecar is never deleted and carries no content."
    ),
    ("doctor_report.py", "_doctor_gpu_search_runtime_probe", "Path.write_text"): (
        "`probe_file` is created from a `TemporaryDirectory()` opened in THIS SAME function "
        "(`with TemporaryDirectory(...) as temp_dir: probe_file = Path(temp_dir) / 'probe.log'`) "
        "-- a self-contained temp artifact, never published outside the function's own scope."
    ),
    ("agent_capsule.py", "_agent_gpu_evidence", "Path.write_text"): (
        "`probe_dir` is created from a `TemporaryDirectory(prefix='tg-agent-gpu-probe-')` opened "
        "in THIS SAME function -- the identical self-contained-temp-artifact shape as "
        "`main.py::_doctor_gpu_search_runtime_probe` above (same probe.log sentinel pattern), "
        "never published outside the function's own scope."
    ),
    ("marked_text.py", "search_decoded", "builtin.open"): (
        "The file is created inside a `TemporaryDirectory(prefix='tg-text-')` opened in THIS SAME "
        "function: a private decoded copy for one search, deleted afterwards and never published."
    ),
    ("marked_text.py", "search_decoded", "shutil.copyfileobj"): (
        "The file is created inside a `TemporaryDirectory(prefix='tg-text-')` opened in THIS SAME "
        "function: a private decoded copy for one search, deleted afterwards and never published."
    ),
    ("signal_cleanup.py", "_handle", "os.write"): (
        "Writes a fixed notice to fd 2 (stderr) from the signal handler, where a buffered "
        "write can fail as reentrant. Not a caller-selected filesystem destination."
    ),
    ("mcp_batch_worker.py", "_write", "os.write"): (
        "Writes bounded JSON protocol chunks to the already-open result pipe duplicated from "
        "stdout. `check_json_size` and `iter_json_bytes` enforce `MAX_WORKER_OUTPUT_BYTES`; "
        "the descriptor is a pipe, not a caller-selected filesystem destination."
    ),
    ("mcp_batch_worker.py", "main", "os.open"): (
        "Opens the fixed `os.devnull` device, then redirects fd 1 to it so tool diagnostics "
        "cannot mix with the result protocol. This does not open a caller-selected path."
    ),
    ("mcp_batch_worker.py", "main", "builtin.open"): (
        "Rebinds `sys.stdout` to the fixed `os.devnull` device after fd 1 redirection, keeping "
        "tool output separate from the result protocol; no caller-selected path is opened."
    ),
    ("checkpoint_undo_io.py", "stage_snapshot_entry", "os.open"): (
        "Stages regular snapshot files exclusively into undo_checkpoint's private "
        "TemporaryDirectory via O_CREAT|O_EXCL|O_NOFOLLOW from a pinned snapshot source fd."
    ),
    ("checkpoint_undo_io.py", "stage_snapshot_entry", "os.write"): (
        "Writes chunked snapshot bytes read from the pinned source descriptor into the "
        "private TemporaryDirectory staging file."
    ),
    ("lsp_provider_setup.py", "_ensure_node_runtime", "os.replace"): (
        "Three `os.replace` calls share this fingerprint, and NOT all three are the same shape -- "
        "recorded honestly rather than as a single blanket claim. Line `runtime_dir -> backup_dir` "
        "(backup-aside) and line `backup_dir -> runtime_dir` (failure rollback) both relocate the "
        "EXISTING, previously-installed runtime -- the same native-runtime-swap-of-trusted-bytes "
        "exemption as `_repair_windows_python_subprocess_launcher` above. The middle call, "
        "`staged_dir -> runtime_dir`, DOES publish freshly-downloaded content (staged_dir holds "
        "the just-extracted Node archive) -- structurally the same shape as `_install_release_"
        "native_frontdoor`'s os.replace (VIOLATING, pinned below), except this one operates on a "
        "DIRECTORY TREE, which `atomic_write_bytes`/`atomic_write_bytes_anchored` cannot write at "
        "all (they publish a single file's bytes). `os.replace` is the correct atomic primitive "
        "for a directory-level install: POSIX/Windows rename() replaces the destination directory "
        "entry without ever dereferencing it, so it carries no destination-symlink-follow risk "
        "either way. Sanctioned as a structural gap (no directory-level equivalent of the shared "
        "helper exists to route through), not a rubber stamp -- the archive itself is checksum-"
        "verified (`_verify_node_archive`) before this swap. Contrast with the `shutil.move` call "
        "at the TOP of this same function (line ~356, staging `extracted_dir` into `staged_dir`), "
        "which is NOT sanctioned: `shutil.move` CAN follow an existing destination symlink when "
        "the target looks like a directory, unlike `os.replace` -- a real, cited, un-fixed gap "
        "(see `_EXPECTED_VIOLATING`)."
    ),
    ("lsp_provider_setup.py", "_safe_extract_tar", "archive.extractall"): (
        "Preceded by an explicit zip-slip guard in the SAME function (audit S6, CVE-2007-4559 "
        "class): every member path AND every symlink/hardlink target is resolved and checked "
        "against the destination root before `extractall` runs, with `filter='data'` hardening on "
        "Python 3.12+. Its one caller (`_extract_archive`, itself called only from "
        "`_ensure_node_runtime`) always passes a `TemporaryDirectory()`-derived destination."
    ),
    ("lsp_provider_setup.py", "_safe_extract_zip", "archive.extractall"): (
        "Same zip-slip guard shape as `_safe_extract_tar` above (member-path containment check "
        "before extractall), same caller chain into a `TemporaryDirectory()`-derived destination."
    ),
    ("lsp_provider_setup.py", "_write_package_json", "Path.write_text"): (
        'Fixed-content package.json manifest (a hardcoded `{"name": ..., "private": True}` '
        "dict), no externally-sourced bytes, guarded by `if package_json.exists(): return` so an "
        "existing file is never overwritten -- same fixed-content-marker shape as `main.py::_"
        "write_windows_exe_bridge_marker` above."
    ),
    ("ast_workflows.py", "test_command", "Path.write_text"): (
        "`temp_name` (the snippet fallback-path write) is written inside `with TemporaryDirectory"
        "(prefix='.tg_test_session_', dir=project_cfg['root_dir']) as session_temp:` opened in "
        "THIS SAME function two-hundred-odd lines above -- `session_temp_path = Path(session_temp)"
        ".resolve()` -- the identical self-contained-temp-artifact shape as `main.py::_doctor_gpu_"
        "search_runtime_probe` above, never published outside the function's own scope. Contrast "
        "with `_batch_search_snippets` below (now routed, not sanctioned): that function receives "
        "the same `session_temp_path` only as a caller-supplied PARAMETER, so confinement cannot "
        "be proven from its own signature -- the boundary this table draws is whether the "
        "TemporaryDirectory is opened in the SAME function as the write, not merely whether the "
        "actual runtime value happens to be confined today."
    ),
    ("lsp_provider_setup.py", "_download", "os.open"): (
        "H2 fix: claims `destination` exclusively via O_CREAT|O_EXCL|O_NOFOLLOW BEFORE the "
        "streamed download starts, then writes through that SAME held fd for the whole transfer -- "
        "the technique later mirrored by `main.py::_download_native_frontdoor_asset`'s os.open "
        "entry above (that call used to close the fd and let urlretrieve reopen the path by name, "
        "a narrow reopen-gap; a follow-up closed it by adopting this same held-fd streaming "
        "approach). This call never closes or reopens -- there is no window between the claim and "
        "the first byte written for a symlink to be swapped in. `atomic_write_bytes` requires the "
        "whole payload in memory up front, which is unsuited to a size-capped streaming download, "
        "so this is the correct alternative primitive rather than a gap left unrouted."
    ),
    ("session_daemon.py", "_write_daemon_metadata_windows", "os.open"): (
        "Audited (#211, #81, #13), documented hand-rolled re-derivation of the shared atomic-write "
        "pattern, needed because the temp file is made private at creation "
        "(`_create_private_file`), which `atomic_write_bytes_anchored` does not offer. This "
        "os.open call is the fallback when that fails; it carries the same O_CREAT|O_EXCL flag as the "
        "shared helper's own temp creation, plus its own `path.is_symlink()` precheck on the "
        "published path (added specifically because this function does NOT get that check for "
        "free by calling the helper) -- see the docstring at this function's definition. A "
        "well-motivated hand-rolled re-derivation is still not literally 'the helper', per this "
        "detector's own `test_tempfile_to_publish_flow_is_detected` control, so it is sanctioned "
        "here explicitly rather than silently passing as helper-backed."
    ),
    (
        "session_daemon.py",
        "_write_daemon_metadata_windows",
        "tensor_grep.cli._index_lock.replace_with_retry",
    ): (
        "The publish step of the SAME hand-rolled sequence as the os.open entry directly above -- "
        "reuses the shared `replace_with_retry` primitive for the actual atomic rename (identical "
        "safety property to every other sanctioned `os.replace`/`replace_with_retry` entry in this "
        "table), but the function AROUND it is a bespoke re-derivation, not a call INTO "
        "`atomic_write_bytes_anchored`, so the detector correctly does not credit it as helper-"
        "backed. Same rationale as the os.open entry above; sanctioned together."
    ),
    ("session_daemon_trust.py", "_write_secret_posix", "os.open"): (
        "Round 7: the per-user daemon secret is created RELATIVE to a verified directory fd "
        "(`os.open(..., dir_fd=)` for the temp file, `os.link(..., src_dir_fd/dst_dir_fd)` to publish "
        "without replacing, `os.unlink(..., dir_fd=)` for the temp name), so a swapped path "
        "component cannot redirect the write. `atomic_write_bytes_anchored` is path-based and "
        "cannot express dir_fd-relative creation; it remains the fallback where dir_fd is unsupported. "
        "Every READ of the secret is by fd as well."
    ),
    ("session_daemon_start_capture.py", "spawn_daemon_subprocess", "os.open"): (
        "Creates a uuid4-named temporary stderr capture beside daemon metadata with "
        "O_CREAT|O_EXCL|O_NOFOLLOW and mode 0600. The child writes through the held binary fd; "
        "the parent reads that same fd and unlinks the scratch file without publishing it."
    ),
    ("checkpoint_undo_io.py", "publish_restored_symlink", "os.replace"): (
        "C5-F1: POSIX dir_fd-relative atomic symlink publication beneath a "
        "pin_confined_directory-verified parent; atomic_write_bytes_confined writes regular-file "
        "bytes and cannot create or replace symlink objects."
    ),
    (
        "checkpoint_undo_io.py",
        "publish_restored_symlink",
        "tensor_grep.cli._index_lock.replace_with_retry",
    ): (
        "C5-F1: Windows atomic symlink publication under a pin_confined_directory-verified "
        "parent, re-running parent/leaf identity precheck before each retry attempt."
    ),
    ("io/windows_publication.py", "_rename_when_free", "os.rename"): (
        "For `replace_running`: moves the EXISTING tg.exe aside (Windows cannot replace a running program) and, if the "
        "new file cannot take its name, back again. The new bytes are published by "
        "`rename_open` through their held handle, not by this call."
    ),
}

_EXPECTED_HELPER_BACKED = {
    (
        "git_exclude_hygiene.py",
        "ensure_git_info_exclude",
        "tensor_grep.cli._index_lock.atomic_write_bytes",
    ),
    ("codemap_pinned.py", "write", "tensor_grep.cli._index_lock.atomic_write_bytes_confined"),
    (
        "session_resume_service.py",
        "session_prepare",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "codemap_publication.py",
        "publication_lock",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "ast_scan.py",
        "_write_json_refuse_symlink",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "mcp_ruleset_snapshot.py",
        "_snapshot_ruleset_scope",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "mcp_ruleset_snapshot.py",
        "_snapshot_ruleset_scope.copy_posix",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "mcp_ruleset_snapshot.py",
        "_snapshot_ruleset_scope.copy_windows",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "ast_scaffold.py",
        "_write_ast_project_scaffold",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    ("routers/ast_security.py", "new", "tensor_grep.cli._index_lock.atomic_write_bytes_anchored"),
    (
        "session_daemon_trust.py",
        "_write_secret_posix",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    ("codemap.py", "_atomic_write_text", "tensor_grep.cli._index_lock.atomic_write_bytes"),
    (
        "audit_manifest.py",
        "_write_history_index",
        "tensor_grep.cli._index_lock.atomic_write_json",
    ),
    (
        "checkpoint_store.py",
        "_write_json_atomic",
        "tensor_grep.cli._index_lock.atomic_write_json",
    ),
    ("agent_installer.py", "_atomic_write_text", "tensor_grep.cli._index_lock.atomic_write_bytes"),
    ("dogfood.py", "_write_json_atomic", "tensor_grep.cli._index_lock.atomic_write_bytes"),
    (
        "evidence_signing.py",
        "_write_private_key_atomic",
        "tensor_grep.cli._index_lock.atomic_write_bytes",
    ),
    ("evidence_signing.py", "generate_keypair", "tensor_grep.cli._index_lock.atomic_write_bytes"),
    (
        "ledger_store.py",
        "_write_findings_index",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    ("ledger_store.py", "_write_index", "tensor_grep.cli._index_lock.atomic_write_bytes_confined"),
    (
        "ledger_store.py",
        "record_finding",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    ("session_store.py", "_write_json_atomic", "tensor_grep.cli._index_lock.atomic_write_json"),
    (
        "session_store.py",
        "_write_session_json",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "ast_workflow_rules.py",
        "_batch_search_snippets",
        "tensor_grep.cli._index_lock.atomic_write_bytes",
    ),
    (
        "checkpoint_undo_io.py",
        "publish_restored_file",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "checkpoint_undo_io.py",
        "_write_for_this_user",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "lsp_provider_setup.py",
        "_copy_binary_to_managed",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "lsp_provider_setup.py",
        "_extract_rust_analyzer_exe_from_zip",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "lsp_provider_setup.py",
        "_download_rust_analyzer",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "native_frontdoor.py",
        "_write_native_frontdoor_metadata",
        "tensor_grep.cli._index_lock.atomic_write_bytes_anchored",
    ),
    (
        "native_frontdoor.py",
        "_publish_native_publication_target",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "windows_launcher.py",
        "_publish_windows_write_target",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "checkpoint_retention.py",
        "commit_rebuilt_index",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
    (
        "checkpoint_retention.py",
        "record_evicted_checkpoint_ids",
        "tensor_grep.cli._index_lock.atomic_write_bytes_confined",
    ),
}

_EXPECTED_SANCTIONED = {
    ("signal_cleanup.py", "_handle", "os.write"),
    ("io/directory_publication.py", "publish_directory_no_replace", "os.rename"),
    ("io/confined.py", "_unlink_expected_file_at", "os.rename"),
    ("symbols_cache_io.py", "_try_cache_lock", "os.open"),
    ("io/confined.py", "publish_confined", "os.open"),
    ("io/confined.py", "publish_confined", "os.replace"),
    ("dogfood_features.py", "_build_fixture", "Path.write_text"),
    ("dogfood_features.py", "main", "Path.write_text"),
    ("dogfood_regressions.py", "run_regressions", "Path.write_text"),
    ("native_frontdoor.py", "_download_native_frontdoor_asset", "os.open"),
    ("_index_lock.py", "replace_with_retry", "os.replace"),
    ("_index_lock.py", "atomic_write_bytes_anchored", "os.open"),
    ("_index_lock.py", "publish_new_lock_file", "os.open"),
    ("_index_lock.py", "publish_new_lock_file", "os.write"),
    ("_index_lock.py", "_open_os_lock_file", "os.open"),
    ("doctor_report.py", "_doctor_gpu_search_runtime_probe", "Path.write_text"),
    ("agent_capsule.py", "_agent_gpu_evidence", "Path.write_text"),
    ("checkpoint_undo_io.py", "stage_snapshot_entry", "os.open"),
    ("checkpoint_undo_io.py", "stage_snapshot_entry", "os.write"),
    ("marked_text.py", "search_decoded", "builtin.open"),
    ("marked_text.py", "search_decoded", "shutil.copyfileobj"),
    ("mcp_batch_worker.py", "_write", "os.write"),
    ("mcp_batch_worker.py", "main", "os.open"),
    ("mcp_batch_worker.py", "main", "builtin.open"),
    ("lsp_provider_setup.py", "_ensure_node_runtime", "os.replace"),
    ("lsp_provider_setup.py", "_safe_extract_tar", "archive.extractall"),
    ("lsp_provider_setup.py", "_safe_extract_zip", "archive.extractall"),
    ("lsp_provider_setup.py", "_write_package_json", "Path.write_text"),
    ("ast_workflows.py", "test_command", "Path.write_text"),
    ("lsp_provider_setup.py", "_download", "os.open"),
    ("session_daemon.py", "_write_daemon_metadata_windows", "os.open"),
    (
        "session_daemon.py",
        "_write_daemon_metadata_windows",
        "tensor_grep.cli._index_lock.replace_with_retry",
    ),
    ("session_daemon_trust.py", "_write_secret_posix", "os.open"),
    ("session_daemon_start_capture.py", "spawn_daemon_subprocess", "os.open"),
    ("checkpoint_undo_io.py", "publish_restored_symlink", "os.replace"),
    (
        "checkpoint_undo_io.py",
        "publish_restored_symlink",
        "tensor_grep.cli._index_lock.replace_with_retry",
    ),
    ("io/windows_publication.py", "_rename_when_free", "os.rename"),
}

_EXPECTED_VIOLATING = {
    ("lsp_provider_setup.py", "_ensure_node_runtime", "shutil.move"),
}
