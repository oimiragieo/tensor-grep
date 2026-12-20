#![allow(unused_imports, dead_code)]
use crate::native_multi_pattern::collect_native_multi_pattern_matches;
use crate::validation_rollback::{
    collect_validation_rollback_snapshots, emit_rollback_status,
    restore_after_audit_manifest_failure, restore_validation_rollback_snapshots,
    retained_validation_targets, ValidationRollbackSummary,
};
use anyhow::Context;
#[cfg(feature = "cuda")]
use clap::ValueEnum;
use clap::{Args, CommandFactory, Parser, Subcommand};
use hmac::{Hmac, Mac};
use tensor_grep_rs::rg_passthrough::generated_scan_dir_names;
// Bug #88/#480/#100: `implicit_search_walk_exceeds_ceiling` (the WALK-ceiling probe) moved to
// `rg_passthrough.rs` (a library module, not this binary crate root) -- see the breadcrumb
// comment above `parse_early_ripgrep_args`. `WalkBuilder`'s only remaining consumer in THIS file
// is `count_search_corpus_bytes`, which is cuda-gated, so both imports are cuda-gated now.
use crate::main_env::env_flag_enabled;
use crate::search_files::format_broad_generated_scan_error;
use crate::search_flag_registry::{
    raw_args_contain_any_flag, search_args_contain_any_flag, SEARCH_OPTION_FIRST_FLAGS,
    SEARCH_PYTHON_PASSTHROUGH_FLAGS,
};
#[cfg(feature = "cuda")]
use ignore::overrides::OverrideBuilder;
#[cfg(feature = "cuda")]
use ignore::WalkBuilder;
use process_control::{ChildExt, Control};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::ffi::{OsStr, OsString};
#[cfg(feature = "cuda")]
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Mutex, OnceLock};
use std::time::Instant;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tensor_grep_rs::backend_ast::{
    AstBackend, AstMatch, AstMetaVariables, BatchRewritePlan, BatchRewriteRule, VerifyResult,
};
use tensor_grep_rs::broken_pipe::error_chain_has_broken_pipe;
use tensor_grep_rs::crossover::{
    run_crossover_calibration, skip_signal_payload, write_crossover_config, NoCudaBuildError,
};
use tensor_grep_rs::exit_codes::exit_with_run_error;
#[cfg(feature = "cuda")]
use tensor_grep_rs::gpu_native::{
    benchmark_cuda_graph_search_paths, benchmark_pageable_transfer_throughput,
    benchmark_pinned_transfer_throughput, enumerate_cuda_devices, gpu_native_search_paths_multi,
    probe_device_allocation, GpuNativeSearchConfig, GpuNativeSearchStats, GpuPipelineStats,
};
use tensor_grep_rs::index::TrigramIndex;
use tensor_grep_rs::index_mmap::{mmap_index_path, LoadedIndex, MmapIndex};
use tensor_grep_rs::native_search::{
    defaulted_scope_fields, emit_index_binary_match_warning, native_json_text_fields,
    native_search_pattern_compiles, run_native_search, smart_case_pattern_is_case_insensitive,
    NativeSearchConfig, SearchStats,
};
use tensor_grep_rs::python_sidecar::{
    execute_python_passthrough_command, execute_python_passthrough_command_captured,
    execute_python_passthrough_command_with_stdin, execute_sidecar_command, SidecarError,
};
use tensor_grep_rs::rg_passthrough::{
    apply_last_ignore_wins, execute_ripgrep_pcre2_version, execute_ripgrep_search,
    execute_ripgrep_type_list, extract_search_tail_with_matches, implicit_search_paths,
    is_unbounded_implicit_search_walk_refusal, ripgrep_is_available, RipgrepSearchArgs,
};
use tensor_grep_rs::routing::{
    gpu_proof_fields, native_can_serve_plain_text, plain_text_native_cheap_checks_pass,
    plain_text_native_flag_token_is_allowed, route_search, BackendSelection, IndexRoutingState,
    PlainTextNativeRequest, RoutingDecision, SearchRoutingCalibration, SearchRoutingConfig,
};
use tensor_grep_rs::search_error::{
    self, exit_json_search_runtime_error_if_needed, exit_structured_search_error_if_needed,
    handle_search_runtime_error, refuse_structured_pcre2,
};

// Root identity also appears in positional help generated from this binary.
use crate::cli_app::*;
use crate::*;

pub(crate) fn sha256_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    let digest = hasher.finalize();
    let mut output = String::with_capacity(digest.len() * 2);
    for byte in digest {
        output.push_str(&format!("{byte:02x}"));
    }
    output
}

const MCP_AUDIT_MANIFEST_AUTH_ENV: &str = "TG_MCP_AUDIT_MANIFEST_AUTHORIZATION";
const MCP_AUTHORIZED_MANIFEST_MAX_BYTES: u64 = 256 * 1024 * 1024;
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct AuthorizedManifestAncestor {
    path: PathBuf,
    identity: [String; 2],
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct AuditManifestAuthorization {
    version: u8,
    path: PathBuf,
    expected_sha256: Option<String>,
    expected_file_identity: Option<[String; 2]>,
    parent_identity: Option<[String; 2]>,
    ancestor: Option<AuthorizedManifestAncestor>,
}

fn error_is_not_found(error: &anyhow::Error) -> bool {
    error.chain().any(|cause| {
        cause
            .downcast_ref::<io::Error>()
            .is_some_and(|io_error| io_error.kind() == io::ErrorKind::NotFound)
    })
}

fn previous_manifest_digest_bytes(previous_bytes: &[u8]) -> String {
    let previous_value: Option<serde_json::Value> = serde_json::from_slice(previous_bytes).ok();
    previous_value
        .as_ref()
        .and_then(|value| value.get("manifest_sha256"))
        .and_then(|value| value.as_str())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| sha256_hex(previous_bytes))
}

pub(crate) fn prepare_authorized_audit_manifest_target(
    path: &Path,
    authorization_json: &str,
) -> anyhow::Result<(tensor_grep_rs::safe_write::AnchoredTarget, Option<Vec<u8>>)> {
    use tensor_grep_rs::safe_write::AnchoredDirectory;

    let authorization: AuditManifestAuthorization = serde_json::from_str(authorization_json)
        .context("invalid MCP audit manifest authorization")?;
    anyhow::ensure!(
        authorization.version == 2,
        "unsupported MCP audit manifest authorization version"
    );
    anyhow::ensure!(
        authorization.path == path,
        "MCP audit manifest authorization path mismatch"
    );
    let parent_path = path
        .parent()
        .ok_or_else(|| anyhow::anyhow!("audit manifest has no parent directory"))?;
    let leaf_name = path
        .file_name()
        .ok_or_else(|| anyhow::anyhow!("audit manifest has no file name"))?;

    let parent = if let Some(expected_parent) = authorization.parent_identity.as_ref() {
        anyhow::ensure!(
            authorization.ancestor.is_none(),
            "MCP audit manifest authorization has conflicting parent identities"
        );
        let parent = AnchoredDirectory::open(parent_path)?;
        anyhow::ensure!(
            parent.authorization_identity()? == *expected_parent,
            "MCP audit manifest parent changed after authorization"
        );
        parent
    } else {
        let ancestor = authorization.ancestor.as_ref().ok_or_else(|| {
            anyhow::anyhow!("MCP audit manifest authorization has no parent identity")
        })?;
        let mut parent = AnchoredDirectory::open(&ancestor.path)?;
        anyhow::ensure!(
            parent.authorization_identity()? == ancestor.identity,
            "MCP audit manifest ancestor changed after authorization"
        );
        let missing_parent = parent_path.strip_prefix(&ancestor.path).map_err(|_| {
            anyhow::anyhow!("MCP audit manifest parent escapes its authorized ancestor")
        })?;
        for component in missing_parent.components() {
            let std::path::Component::Normal(name) = component else {
                anyhow::bail!("MCP audit manifest parent is not a normalized child path")
            };
            // Every component below the nearest authorized ancestor was absent at approval.
            // Exclusive creation refuses an attacker-created directory instead of adopting it.
            parent = parent.create_child(name)?;
        }
        parent
    };

    let target = parent.target(leaf_name)?;
    let previous_bytes = match authorization.expected_sha256.as_deref() {
        Some(expected_sha256) => {
            let expected_file_identity =
                authorization
                    .expected_file_identity
                    .as_ref()
                    .ok_or_else(|| {
                        anyhow::anyhow!("MCP audit manifest authorization has no file identity")
                    })?;
            anyhow::ensure!(
                target.authorization_identity()? == *expected_file_identity,
                "MCP audit manifest file changed after authorization"
            );
            anyhow::ensure!(
                expected_sha256.len() == 64
                    && expected_sha256.bytes().all(|byte| byte.is_ascii_hexdigit()),
                "invalid MCP audit manifest authorization digest"
            );
            let bytes = target.read_bounded(MCP_AUTHORIZED_MANIFEST_MAX_BYTES)?;
            target.require_single_link()?;
            anyhow::ensure!(
                sha256_hex(&bytes).eq_ignore_ascii_case(expected_sha256),
                "MCP audit manifest changed after authorization"
            );
            Some(bytes)
        }
        None => {
            anyhow::ensure!(
                authorization.expected_file_identity.is_none(),
                "MCP audit manifest authorization has unexpected file identity"
            );
            match target.metadata() {
                Ok(_) => anyhow::bail!("MCP audit manifest appeared after authorization"),
                Err(error) if error_is_not_found(&error) => None,
                Err(error) => return Err(error),
            }
        }
    };
    Ok((target, previous_bytes))
}

fn prepare_audit_manifest_target(
    path: &Path,
) -> anyhow::Result<(tensor_grep_rs::safe_write::AnchoredTarget, Option<Vec<u8>>)> {
    if let Some(raw_authorization) = env::var_os(MCP_AUDIT_MANIFEST_AUTH_ENV) {
        let authorization_json = raw_authorization
            .into_string()
            .map_err(|_| anyhow::anyhow!("MCP audit manifest authorization is not UTF-8"))?;
        return prepare_authorized_audit_manifest_target(path, &authorization_json);
    }

    use tensor_grep_rs::safe_write::AnchoredDirectory;

    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        env::current_dir()?.join(path)
    };
    let parent_path = absolute
        .parent()
        .ok_or_else(|| anyhow::anyhow!("audit manifest has no parent directory"))?;
    let leaf_name = absolute
        .file_name()
        .ok_or_else(|| anyhow::anyhow!("audit manifest has no file name"))?;
    let mut existing_parent = parent_path;
    let mut missing_names = Vec::<OsString>::new();
    loop {
        let probe = if existing_parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            existing_parent
        };
        match std::fs::symlink_metadata(probe) {
            Ok(_) => {
                existing_parent = probe;
                break;
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                let name = existing_parent.file_name().ok_or_else(|| {
                    anyhow::anyhow!(
                        "audit manifest parent has no existing ancestor: {}",
                        parent_path.display()
                    )
                })?;
                missing_names.push(name.to_os_string());
                existing_parent = existing_parent.parent().unwrap_or_else(|| Path::new("."));
            }
            Err(error) => return Err(error.into()),
        }
    }
    let mut parent = AnchoredDirectory::open(existing_parent)
        .context("audit manifest parent refused by anchored directory open")?;
    for name in missing_names.iter().rev() {
        parent = parent.create_child(name)?;
    }
    let target = parent.target(leaf_name)?;
    let previous_bytes = match target.read_bounded(MCP_AUTHORIZED_MANIFEST_MAX_BYTES) {
        Ok(bytes) => {
            target.require_single_link()?;
            Some(bytes)
        }
        Err(error) if error_is_not_found(&error) => None,
        Err(error) => return Err(error),
    };
    Ok((target, previous_bytes))
}

pub(crate) fn canonical_manifest_bytes(manifest: &RewriteAuditManifest) -> anyhow::Result<Vec<u8>> {
    let mut value = serde_json::to_value(manifest)?;
    value
        .as_object_mut()
        .expect("rewrite audit manifest should serialize as an object")
        .remove("manifest_sha256");
    value
        .as_object_mut()
        .expect("rewrite audit manifest should serialize as an object")
        .remove("signature");
    Ok(serde_json::to_vec_pretty(&value)?)
}

pub(crate) fn previous_manifest_digest(path: &Path) -> anyhow::Result<String> {
    let previous_bytes = std::fs::read(path)
        .with_context(|| format!("failed to read previous audit manifest {}", path.display()))?;
    Ok(previous_manifest_digest_bytes(&previous_bytes))
}

pub(crate) fn collect_pre_apply_hashes(
    edits: &[tensor_grep_rs::backend_ast::RewriteEdit],
) -> anyhow::Result<BTreeMap<String, String>> {
    let mut hashes = BTreeMap::new();
    for file in edits
        .iter()
        .map(|edit| edit.file.clone())
        .collect::<std::collections::BTreeSet<_>>()
    {
        let bytes = tensor_grep_rs::safe_write::read_bytes_or_mcp_primary(
            &file,
            tensor_grep_rs::backend_ast::MAX_REWRITE_FILE_BYTES,
        )
        .with_context(|| format!("failed to read {} for audit manifest", file.display()))?;
        hashes.insert(file.to_string_lossy().to_string(), sha256_hex(&bytes));
    }
    Ok(hashes)
}

/// Delegates to the single implementation in the lib crate
/// (`tensor_grep_rs::safe_write`). It lived HERE, in the binary crate, which is why
/// `backend_ast::direct_write_file` (lib crate) could not reach it and used a bare
/// `std::fs::write` -- the `--apply`-writes-through-a-symlink hole. Kept as a thin alias so the
/// existing audit-manifest / checkpoint / rollback call sites read unchanged.
pub(crate) fn write_bytes_refuse_symlink(path: &Path, bytes: &[u8]) -> anyhow::Result<()> {
    tensor_grep_rs::safe_write::write_bytes_refuse_symlink(path, bytes)
}

pub(crate) struct AuditManifestWriteInput<'a> {
    pub(crate) path: &'a Path,
    pub(crate) prepared_target: (tensor_grep_rs::safe_write::AnchoredTarget, Option<Vec<u8>>),
    pub(crate) lang: &'a str,
    pub(crate) root_path: &'a str,
    pub(crate) edits: &'a [tensor_grep_rs::backend_ast::RewriteEdit],
    pub(crate) plan_total_edits: usize,
    pub(crate) checkpoint: Option<&'a CheckpointCreateSummary>,
    pub(crate) validation: Option<&'a ValidationSummary>,
    pub(crate) before_hashes: &'a BTreeMap<String, String>,
    pub(crate) signing_key_path: Option<&'a Path>,
}

pub(crate) fn write_audit_manifest_for_plan(
    input: AuditManifestWriteInput<'_>,
) -> anyhow::Result<AuditManifestSummary> {
    write_audit_manifest_for_plan_with_publisher(input, |target, bytes| {
        target.publish_atomic_preserving_permissions(bytes)
    })
}

pub(crate) fn write_audit_manifest_for_plan_with_publisher<P>(
    input: AuditManifestWriteInput<'_>,
    publish: P,
) -> anyhow::Result<AuditManifestSummary>
where
    P: FnOnce(
        &tensor_grep_rs::safe_write::AnchoredTarget,
        &[u8],
    ) -> Result<(), tensor_grep_rs::safe_write::AtomicPublishError>,
{
    let AuditManifestWriteInput {
        path,
        prepared_target: (manifest_target, previous_manifest_bytes),
        lang,
        root_path,
        edits,
        plan_total_edits,
        checkpoint,
        validation,
        before_hashes,
        signing_key_path,
    } = input;
    if let Some(expected_bytes) = previous_manifest_bytes.as_deref() {
        let current_bytes = manifest_target.read_bounded(MCP_AUTHORIZED_MANIFEST_MAX_BYTES)?;
        anyhow::ensure!(
            current_bytes == expected_bytes,
            "audit manifest changed after authorization"
        );
    }
    let previous_manifest_sha256 = previous_manifest_bytes
        .as_deref()
        .map(previous_manifest_digest_bytes);

    let mut by_file: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for edit in edits {
        by_file
            .entry(edit.file.to_string_lossy().to_string())
            .or_default()
            .push(edit.id.clone());
    }

    let mut files = Vec::with_capacity(by_file.len());
    for (file, edit_ids) in by_file {
        let after_bytes = tensor_grep_rs::safe_write::read_bytes_or_mcp_primary(
            Path::new(&file),
            tensor_grep_rs::backend_ast::MAX_REWRITE_FILE_BYTES,
        )
        .with_context(|| format!("failed to read {} for audit manifest", file))?;
        let before_sha256 = before_hashes
            .get(&file)
            .cloned()
            .ok_or_else(|| anyhow::anyhow!("missing pre-apply hash for {file}"))?;
        files.push(RewriteAuditManifestFile {
            path: file.clone(),
            edit_ids,
            before_sha256,
            after_sha256: sha256_hex(&after_bytes),
        });
    }

    let manifest = RewriteAuditManifest {
        version: JSON_OUTPUT_VERSION,
        kind: "rewrite-audit-manifest",
        // ISO-8601 UTC (audit C1/M5): matches the Python checkpoint `created_at` format and
        // keeps `audit-history` time-ordering working (`_parse_timestamp`). NOT a bare epoch.
        created_at: audit_manifest_timestamp_string(),
        lang: lang.to_string(),
        path: root_path.to_string(),
        plan_total_edits,
        applied_edit_ids: edits.iter().map(|edit| edit.id.clone()).collect(),
        previous_manifest_sha256,
        checkpoint: checkpoint.cloned(),
        validation: validation.cloned(),
        files,
        manifest_sha256: None,
        signature: None,
    };

    let mut manifest = manifest;
    let canonical_bytes = canonical_manifest_bytes(&manifest)?;
    manifest.manifest_sha256 = Some(sha256_hex(&canonical_bytes));
    if let Some(signing_key_path) = signing_key_path {
        let key_bytes = read_bounded_regular_key(signing_key_path, 4096)?;
        let mut mac = Hmac::<Sha256>::new_from_slice(&key_bytes)
            .map_err(|_| anyhow::anyhow!("invalid audit signing key"))?;
        mac.update(&canonical_bytes);
        let signature_bytes = mac.finalize().into_bytes();
        let mut signature_value = String::with_capacity(signature_bytes.len() * 2);
        for byte in signature_bytes {
            signature_value.push_str(&format!("{byte:02x}"));
        }
        manifest.signature = Some(AuditManifestSignature {
            kind: "hmac-sha256",
            key_path: signing_key_path.to_string_lossy().to_string(),
            value: signature_value,
        });
    }

    let manifest_bytes = serde_json::to_vec_pretty(&manifest)?;
    if let Err(failure) = publish(&manifest_target, &manifest_bytes) {
        if !failure.published {
            return Err(failure.error)
                .with_context(|| format!("failed to write audit manifest {}", path.display()));
        }
        eprintln!(
            "warning: audit manifest {} was published but durability confirmation failed: {:#}",
            path.display(),
            failure.error
        );
    }

    Ok(AuditManifestSummary {
        path: path.to_string_lossy().to_string(),
        file_count: manifest.files.len(),
        applied_edit_count: manifest.applied_edit_ids.len(),
        signed: manifest.signature.is_some(),
        signature_kind: manifest.signature.as_ref().map(|signature| signature.kind),
    })
}

pub(crate) fn classify_audit_verify_error_code(err: &anyhow::Error) -> &'static str {
    for cause in err.chain() {
        if let Some(io_err) = cause.downcast_ref::<io::Error>() {
            if io_err.kind() == io::ErrorKind::NotFound {
                return "not_found";
            }
        }
        if cause.downcast_ref::<serde_json::Error>().is_some() {
            return "invalid_input";
        }
    }
    let message = err.to_string();
    if message.contains("must be a JSON object") || message.contains("invalid audit signing key") {
        "invalid_input"
    } else {
        "internal_error"
    }
}

pub(crate) fn audit_verify_error_payload(
    manifest_path: &Path,
    err: &anyhow::Error,
) -> serde_json::Value {
    let message = err.to_string();
    let code = classify_audit_verify_error_code(err);
    let resolved_manifest =
        std::fs::canonicalize(manifest_path).unwrap_or_else(|_| manifest_path.to_path_buf());
    serde_json::json!({
        "version": JSON_OUTPUT_VERSION,
        "schema_version": JSON_OUTPUT_VERSION,
        "routing_backend": "AuditManifest",
        "routing_reason": "audit-manifest-verify",
        "sidecar_used": false,
        "manifest_path": tensor_grep_rs::clean_windows_extended_path(&resolved_manifest),
        "valid": false,
        "errors": [message],
        "error": {
            "code": code,
            "message": message,
        },
    })
}

pub(crate) fn verify_audit_manifest_payload(
    args: &AuditVerifyArgs,
) -> anyhow::Result<AuditManifestVerifyJson> {
    let p = &args.manifest_path;
    let manifest_path = p
        .canonicalize()
        .with_context(|| format!("failed to resolve audit manifest {}", p.display()))?;
    let manifest_bytes = std::fs::read(&manifest_path)
        .with_context(|| format!("failed to read audit manifest {}", manifest_path.display()))?;
    let manifest: RewriteAuditManifestRead = serde_json::from_slice(&manifest_bytes)
        .with_context(|| format!("failed to parse audit manifest {}", manifest_path.display()))?;

    let mut manifest_value: serde_json::Value = serde_json::from_slice(&manifest_bytes)
        .with_context(|| format!("failed to parse audit manifest {}", manifest_path.display()))?;
    let object = manifest_value
        .as_object_mut()
        .ok_or_else(|| anyhow::anyhow!("audit manifest must be a JSON object"))?;
    object.remove("manifest_sha256");
    object.remove("signature");
    let canonical_bytes = serde_json::to_vec_pretty(&manifest_value)?;

    let expected_digest = sha256_hex(&canonical_bytes);
    let digest_valid = manifest
        .manifest_sha256
        .as_ref()
        .map(|digest| digest == &expected_digest)
        .unwrap_or(false);

    let previous_manifest_path = args
        .previous_manifest
        .as_ref()
        .map(|path| path.canonicalize())
        .transpose()
        .with_context(|| {
            args.previous_manifest
                .as_ref()
                .map(|path| format!("failed to resolve previous manifest {}", path.display()))
                .unwrap_or_default()
        })?;
    let mut chain_valid = true;
    let mut errors = Vec::new();
    if let Some(previous_digest) = manifest.previous_manifest_sha256.as_ref() {
        if let Some(previous_path) = previous_manifest_path.as_ref() {
            let actual_previous_digest = previous_manifest_digest(previous_path)?;
            if previous_digest != &actual_previous_digest {
                chain_valid = false;
                errors.push(
                    "Previous manifest digest does not match previous_manifest_sha256.".to_string(),
                );
            }
        } else {
            chain_valid = false;
            errors.push(
                "Manifest chain digest is present but no previous manifest was provided."
                    .to_string(),
            );
        }
    }

    let signing_key_path = args.signing_key.clone();
    let mut signature_valid = true;
    let signature_kind = manifest
        .signature
        .as_ref()
        .map(|signature| signature.kind.clone());
    if let Some(signature) = manifest.signature.as_ref() {
        if signature.kind != "hmac-sha256" {
            signature_valid = false;
            errors.push(format!("Unsupported signature kind: {}", signature.kind));
        } else if let Some(key_path) = signing_key_path.as_deref() {
            match read_bounded_regular_key(key_path, 4096) {
                Ok(key_bytes) => {
                    let mut mac = Hmac::<Sha256>::new_from_slice(&key_bytes)
                        .map_err(|_| anyhow::anyhow!("invalid audit signing key"))?;
                    mac.update(&canonical_bytes);
                    let signature_matches = decode_hmac_sha256_hex(&signature.value)
                        .is_some_and(|decoded| mac.verify_slice(&decoded).is_ok());
                    if !signature_matches {
                        signature_valid = false;
                        errors.push(
                            "Manifest signature does not match the supplied signing key."
                                .to_string(),
                        );
                    }
                }
                Err(err) => {
                    signature_valid = false;
                    errors.push(err.to_string());
                }
            }
        } else {
            // Never derive the verification key from inside the manifest being verified:
            // a tampered manifest could point key_path at an attacker-controlled key and
            // forge a matching HMAC, defeating tamper-evidence for the default (no
            // --signing-key) invocation. Require an out-of-band key; treat
            // signature.key_path as informational only (audit S2).
            signature_valid = false;
            errors.push(
                "Manifest is hmac-sha256 signed but no --signing-key was provided; refusing to \
                 trust the key_path embedded in the manifest."
                    .to_string(),
            );
        }
    } else if signing_key_path.is_some() {
        signature_valid = false;
        errors.push("Signing key was provided but the manifest is unsigned.".to_string());
    }

    if !digest_valid {
        errors.insert(
            0,
            "Manifest digest does not match manifest_sha256.".to_string(),
        );
    }

    Ok(AuditManifestVerifyJson {
        version: JSON_OUTPUT_VERSION,
        routing_backend: "AuditManifest",
        routing_reason: "audit-manifest-verify",
        sidecar_used: false,
        manifest_path: tensor_grep_rs::clean_windows_extended_path(&manifest_path),
        signing_key_path: signing_key_path
            .as_deref()
            .map(tensor_grep_rs::clean_windows_extended_path),
        previous_manifest_path: previous_manifest_path
            .as_deref()
            .map(tensor_grep_rs::clean_windows_extended_path),
        kind: Some(manifest.kind),
        manifest_sha256: manifest.manifest_sha256,
        previous_manifest_sha256: manifest.previous_manifest_sha256,
        checks: AuditManifestVerifyChecks {
            digest_valid,
            chain_valid,
            signature_valid,
        },
        signature_kind,
        valid: digest_valid && chain_valid && signature_valid,
        errors,
    })
}

pub(crate) fn emit_validation_status(summary: &ValidationSummary) {
    if summary.validation_targets_truncated {
        eprintln!(
            "[validation] {} edited-file validation target(s) found; only the first --max-validation-targets were run. Rerun with a higher --max-validation-targets to validate the rest.",
            summary.validation_targets_total
        );
    }
    for result in &summary.commands {
        if result.success {
            eprintln!(
                "[validation:{}] passed{}",
                result.kind,
                result
                    .exit_code
                    .map(|code| format!(" (exit code {code})"))
                    .unwrap_or_default()
            );
        } else {
            eprintln!(
                "[validation:{}] failed{}",
                result.kind,
                result
                    .exit_code
                    .map(|code| format!(" (exit code {code})"))
                    .unwrap_or_else(|| " (no exit code)".to_string())
            );
        }
    }
}

pub(crate) fn handle_ast_run(mut args: RunArgs) -> anyhow::Result<()> {
    if args.update_all {
        if args.rewrite.is_none() {
            anyhow::bail!("tg run --update-all requires --rewrite");
        }
        args.apply = true;
    }
    validate_run_args(&args)?;
    if ast_run_requires_python_passthrough(&args) {
        anyhow::ensure!(
            !(args.rewrite.is_some() && env::var_os(MCP_PRIMARY_PATH_AUTH_ENV).is_some()),
            "MCP-authorized rewrites cannot use the Python passthrough"
        );
        let passthrough_args = ast_run_python_passthrough_args(&args)?;
        if args.stdin_flag {
            let mut stdin_bytes = Vec::new();
            io::stdin().read_to_end(&mut stdin_bytes)?;
            return handle_python_passthrough_with_stdin("run", passthrough_args, stdin_bytes);
        }
        return handle_python_passthrough("run", passthrough_args);
    }
    let backend = AstBackend::new();

    if let Some(config_path) = &args.batch_rewrite {
        let config = load_batch_rewrite_config(config_path)?;
        let path = run_batch_path(&args)?;
        if args.apply && !args.diff {
            return handle_ast_batch_rewrite_apply(&backend, &args, &config, path);
        }
        return handle_ast_batch_rewrite(&backend, &args, &config, path);
    }

    let (path, path_was_implicit) = run_search_path_with_origin(&args);
    if args.rewrite.is_some()
        && env::var_os(MCP_PRIMARY_PATH_AUTH_ENV).is_some()
        && (args.checkpoint || args.lint_cmd.is_some() || args.test_cmd.is_some())
    {
        anyhow::bail!(
            "MCP file-scoped rewrites do not support checkpoint creation or external validation commands"
        );
    }
    let primary_path_pin = if args.rewrite.is_some() {
        prepare_mcp_primary_path_pin(path)?
    } else {
        None
    };
    let path = primary_path_pin
        .as_ref()
        .map(|pin| pin.operation_path.as_str())
        .unwrap_or(path);

    if let Some(replacement) = &args.rewrite {
        if args.apply && !args.diff {
            return handle_ast_rewrite_apply(&backend, &args, replacement, path);
        }
        return handle_ast_rewrite(&backend, &args, replacement, path);
    }

    let pattern = run_pattern(&args)?;

    if args.json {
        let stats = backend.search_with_stats(pattern, &args.lang, path)?;
        let match_count = stats.matches.len();
        warn_ast_oversized_files(stats.oversized_files);
        let mut source_contexts = BTreeMap::new();
        emit_ast_json_search_results(
            pattern,
            path,
            stats
                .matches
                .iter()
                .map(|matched| ast_match_to_search_json(matched, &mut source_contexts))
                .collect::<anyhow::Result<Vec<_>>>()?,
            stats.oversized_files,
            path_was_implicit,
            (&args.lang, args.selector.as_deref()),
        )?;
        if stats.oversized_files > 0 {
            std::process::exit(2);
        }
        if match_count == 0 {
            ast_run_remediation::warn_windows_single_quote_ast_pattern(pattern);
            std::process::exit(1);
        }
        return Ok(());
    }

    let stats = backend.search_for_cli_with_stats(pattern, &args.lang, path)?;
    let matches = stats.matches;
    let match_count: usize = matches
        .iter()
        .map(|file_matches| file_matches.matches.len())
        .sum();
    warn_ast_oversized_files(stats.oversized_files);

    if args.verbose {
        emit_verbose_metadata(RoutingDecision::ast());
    }
    ast_run_remediation::emit_cli_run_advisories(
        &args.lang,
        args.selector.as_deref(),
        pattern,
        path,
        &matches,
        match_count,
    );
    if match_count == 0 {
        std::process::exit(if stats.oversized_files > 0 { 2 } else { 1 });
    }
    let stdout = io::stdout();
    let mut stdout = io::BufWriter::new(stdout.lock());
    if args.files_with_matches {
        for file_matches in matches {
            if !file_matches.matches.is_empty() {
                writeln!(stdout, "{}", file_matches.file.display())?;
            }
        }
        stdout.flush()?;
        if stats.oversized_files > 0 {
            std::process::exit(2);
        }
        return Ok(());
    }

    for file_matches in matches {
        for matched in file_matches.matches {
            writeln!(
                stdout,
                "{}:{}:{}",
                file_matches.file.display(),
                matched.line,
                matched.matched_text
            )?;
        }
    }
    stdout.flush()?;
    if stats.oversized_files > 0 {
        std::process::exit(2);
    }

    Ok(())
}

pub(crate) fn ast_run_python_passthrough_args(args: &RunArgs) -> anyhow::Result<Vec<String>> {
    let mut passthrough_args = vec!["--lang".to_string(), args.lang.clone()];
    let pattern = run_pattern(args)?.to_string();
    passthrough_args.push("--pattern".to_string());
    passthrough_args.push(pattern);

    if let Some(path) = run_optional_path(args) {
        passthrough_args.push(path.to_string());
    }
    if args.json {
        passthrough_args.push("--json".to_string());
    }
    if args.files_with_matches {
        passthrough_args.push("--files-with-matches".to_string());
    }
    if let Some(rewrite) = &args.rewrite {
        passthrough_args.push("--rewrite".to_string());
        passthrough_args.push(rewrite.clone());
    }
    if args.apply {
        passthrough_args.push("--apply".to_string());
    }
    if args.verify {
        passthrough_args.push("--verify".to_string());
    }
    if args.checkpoint {
        passthrough_args.push("--checkpoint".to_string());
    }
    if let Some(audit_manifest) = &args.audit_manifest {
        passthrough_args.push("--audit-manifest".to_string());
        passthrough_args.push(audit_manifest.to_string_lossy().into_owned());
    }
    if let Some(audit_signing_key) = &args.audit_signing_key {
        passthrough_args.push("--audit-signing-key".to_string());
        passthrough_args.push(audit_signing_key.to_string_lossy().into_owned());
    }
    if let Some(lint_cmd) = &args.lint_cmd {
        passthrough_args.push("--lint-cmd".to_string());
        passthrough_args.push(lint_cmd.clone());
    }
    if let Some(test_cmd) = &args.test_cmd {
        passthrough_args.push("--test-cmd".to_string());
        passthrough_args.push(test_cmd.clone());
    }
    if let Some(filter_regex) = &args.filter_regex {
        passthrough_args.push("--filter".to_string());
        passthrough_args.push(filter_regex.clone());
    }
    if args.interactive {
        passthrough_args.push("--interactive".to_string());
    }
    if let Some(selector) = &args.selector {
        passthrough_args.push("--selector".to_string());
        passthrough_args.push(selector.clone());
    }
    if let Some(strictness) = &args.strictness {
        passthrough_args.push("--strictness".to_string());
        passthrough_args.push(strictness.clone());
    }
    if args.stdin_flag {
        passthrough_args.push("--stdin".to_string());
    }
    for glob in &args.globs {
        passthrough_args.push("--globs".to_string());
        passthrough_args.push(glob.clone());
    }
    Ok(passthrough_args)
}

pub(crate) fn run_optional_path(args: &RunArgs) -> Option<&str> {
    if args.pattern_option.is_some() {
        return args.positional.first().map(String::as_str);
    }
    args.positional.get(1).map(String::as_str)
}

pub(crate) fn handle_ast_rewrite(
    backend: &AstBackend,
    args: &RunArgs,
    replacement: &str,
    path: &str,
) -> anyhow::Result<()> {
    if args.verbose {
        emit_verbose_metadata(RoutingDecision::ast());
    }

    let pattern = run_pattern(args)?;
    let plan = backend.plan_rewrites(pattern, replacement, &args.lang, path)?;
    let plan = filter_rewrite_plan(&plan, args)?;

    if !plan.rejected_overlaps.is_empty() {
        eprintln!(
            "[rewrite] {} overlapping edit(s) rejected",
            plan.rejected_overlaps.len()
        );
    }

    if plan.edits.is_empty() {
        if args.diff && args.json {
            let payload = RewriteDiffJson {
                version: plan.version,
                routing_backend: plan.routing_backend,
                routing_reason: plan.routing_reason,
                sidecar_used: plan.sidecar_used,
                plan: &plan,
                diff: String::new(),
            };
            println!("{}", serde_json::to_string_pretty(&payload)?);
            return Ok(());
        }
        if args.json {
            println!("{}", serde_json::to_string_pretty(&plan)?);
            return Ok(());
        }
        eprintln!("[rewrite] no matches found, nothing to rewrite");
        return Ok(());
    }

    if !args.apply && !args.diff && args.json {
        println!("{}", serde_json::to_string_pretty(&plan)?);
        return Ok(());
    }
    if args.diff || !args.apply {
        let diff = plan.generate_diff()?;
        if args.json {
            let payload = RewriteDiffJson {
                version: plan.version,
                routing_backend: plan.routing_backend,
                routing_reason: plan.routing_reason,
                sidecar_used: plan.sidecar_used,
                plan: &plan,
                diff,
            };
            println!("{}", serde_json::to_string_pretty(&payload)?);
        } else {
            print!("{diff}");
        }
        return Ok(());
    }

    let files_written = AstBackend::apply_rewrites(&plan)?;
    eprintln!(
        "[rewrite] applied {} edit(s) across {} file(s)",
        plan.edits.len(),
        files_written
    );

    Ok(())
}

#[cfg(test)]
thread_local! {
    static BEFORE_APPLY_VERIFY_HOOK: std::cell::RefCell<Option<Box<dyn FnOnce()>>> =
        const { std::cell::RefCell::new(None) };
}

#[cfg(test)]
pub(crate) fn set_before_apply_verify_hook(hook: impl FnOnce() + 'static) {
    BEFORE_APPLY_VERIFY_HOOK.with(|cell| {
        *cell.borrow_mut() = Some(Box::new(hook));
    });
}

fn verify_applied_edits(
    enabled: bool,
    json: bool,
    verify_fn: impl FnOnce() -> anyhow::Result<VerifyResult>,
) -> anyhow::Result<Option<VerifyResult>> {
    if !enabled {
        return Ok(None);
    }
    #[cfg(test)]
    BEFORE_APPLY_VERIFY_HOOK.with(|cell| {
        if let Some(hook) = cell.borrow_mut().take() {
            hook();
        }
    });
    let v = verify_fn()?;
    if !json {
        if v.mismatches.is_empty() {
            eprintln!("[verify] {}/{} edits verified", v.verified, v.total_edits);
        } else {
            eprintln!(
                "[verify] {}/{} edits verified, {} mismatches",
                v.verified,
                v.total_edits,
                v.mismatches.len()
            );
        }
    }
    Ok(Some(v))
}

pub(crate) fn ensure_apply_postconditions(
    verification: Option<&VerifyResult>,
    validation: Option<&ValidationSummary>,
) -> anyhow::Result<()> {
    if validation.is_some_and(|s| !s.success) {
        anyhow::bail!("post-apply validation failed");
    }
    if let Some(v) = verification.filter(|v| !v.mismatches.is_empty()) {
        anyhow::bail!(
            "post-apply verification failed: {} mismatch(es)",
            v.mismatches.len()
        );
    }
    Ok(())
}

pub(crate) fn handle_ast_rewrite_apply(
    backend: &AstBackend,
    args: &RunArgs,
    replacement: &str,
    path: &str,
) -> anyhow::Result<()> {
    if args.verbose {
        emit_verbose_metadata(RoutingDecision::ast());
    }

    let pattern = run_pattern(args)?;
    let apply_mode = select_rewrite_apply_mode(args);
    let plan = match apply_mode {
        RewriteApplyMode::OneShotFastPath => {
            backend.plan_and_apply(pattern, replacement, &args.lang, path)?
        }
        RewriteApplyMode::PlanThenApply => {
            let plan = backend.plan_rewrites(pattern, replacement, &args.lang, path)?;
            filter_rewrite_plan(&plan, args)?
        }
    };

    if plan.edits.is_empty() {
        if args.json {
            let payload = ApplyVerifyJson {
                version: plan.version,
                routing_backend: plan.routing_backend,
                routing_reason: plan.routing_reason,
                sidecar_used: plan.sidecar_used,
                checkpoint: None,
                audit_manifest: None,
                plan: &plan,
                verification: None,
                validation: None,
                rollback: None,
            };
            println!("{}", serde_json::to_string_pretty(&payload)?);
        } else if !plan.rejected_overlaps.is_empty() {
            eprintln!(
                "[rewrite] {} overlapping edit(s) rejected",
                plan.rejected_overlaps.len()
            );
            eprintln!("[rewrite] no non-overlapping edits applied");
        } else {
            eprintln!("[rewrite] no matches found, nothing to rewrite");
        }
        return Ok(());
    }

    // Bind the requested manifest destination before any checkpoint or source mutation. The
    // retained target handle is reused after apply, so an authorization refusal cannot leave
    // edits applied without the requested audit artifact.
    let mut prepared_audit_manifest = args
        .audit_manifest
        .as_deref()
        .map(prepare_audit_manifest_target)
        .transpose()?;

    let checkpoint = if args.checkpoint {
        let checkpoint = create_checkpoint(path)?;
        if !args.json {
            eprintln!(
                "[checkpoint] created {} ({}, files={})",
                checkpoint.checkpoint_id, checkpoint.mode, checkpoint.file_count
            );
        }
        Some(checkpoint)
    } else {
        None
    };

    let rollback_snapshots =
        if args.lint_cmd.is_some() || args.test_cmd.is_some() || args.audit_manifest.is_some() {
            Some(collect_validation_rollback_snapshots(&plan.edits)?)
        } else {
            None
        };

    let before_hashes = if args.audit_manifest.is_some() {
        Some(collect_pre_apply_hashes(&plan.edits)?)
    } else {
        None
    };

    if apply_mode == RewriteApplyMode::PlanThenApply {
        match rollback_snapshots.as_ref() {
            Some(snapshots) => AstBackend::apply_rewrites_with_targets(
                &plan,
                &retained_validation_targets(snapshots),
            )?,
            None => AstBackend::apply_rewrites(&plan)?,
        };
    }

    if !plan.rejected_overlaps.is_empty() && !args.json {
        eprintln!(
            "[rewrite] {} overlapping edit(s) rejected",
            plan.rejected_overlaps.len()
        );
    }

    if !args.json {
        eprintln!("[rewrite] applied {} edit(s)", plan.edits.len(),);
    }

    let verification = verify_applied_edits(args.verify, args.json, || plan.verify(backend))?;

    let validation = run_post_apply_validation(args, path, &plan.edits);
    if !args.json {
        if let Some(summary) = &validation {
            emit_validation_status(summary);
        }
    }

    let rollback = if let Some(summary) = &validation {
        if !summary.success {
            let rollback = rollback_snapshots
                .as_ref()
                .map(restore_validation_rollback_snapshots);
            if !args.json {
                if let Some(rollback_summary) = &rollback {
                    emit_rollback_status(rollback_summary);
                }
            }
            rollback
        } else {
            None
        }
    } else {
        None
    };

    let audit_manifest = if let Some(audit_manifest_path) = &args.audit_manifest {
        let write_result = write_audit_manifest_for_plan(AuditManifestWriteInput {
            path: audit_manifest_path,
            prepared_target: prepared_audit_manifest
                .take()
                .expect("audit manifest target should be prepared before apply"),
            lang: &args.lang,
            root_path: path,
            edits: &plan.edits,
            plan_total_edits: plan.total_edits,
            checkpoint: checkpoint.as_ref(),
            validation: validation.as_ref(),
            before_hashes: before_hashes
                .as_ref()
                .expect("pre-apply hashes should exist when audit manifest requested"),
            signing_key_path: args.audit_signing_key.as_deref(),
        });
        match write_result {
            Ok(summary) => Some(summary),
            Err(error) => {
                let snapshots = rollback_snapshots
                    .as_ref()
                    .expect("audit manifest apply should retain rollback snapshots");
                if let Err(rollback_error) = restore_after_audit_manifest_failure(snapshots) {
                    return Err(error.context(format!(
                        "audit manifest failed and source rollback also failed: {rollback_error}"
                    )));
                }
                return Err(error.context("audit manifest failed; source edits were rolled back"));
            }
        }
    } else {
        None
    };

    if args.json {
        let payload = ApplyVerifyJson {
            version: plan.version,
            routing_backend: plan.routing_backend,
            routing_reason: plan.routing_reason,
            sidecar_used: plan.sidecar_used,
            checkpoint: checkpoint.as_ref(),
            audit_manifest: audit_manifest.as_ref(),
            plan: &plan,
            verification: verification.as_ref(),
            validation: validation.as_ref(),
            rollback: rollback.as_ref(),
        };
        println!("{}", serde_json::to_string_pretty(&payload)?);
    }

    ensure_apply_postconditions(verification.as_ref(), validation.as_ref())
}

pub(crate) fn handle_ast_batch_rewrite(
    backend: &AstBackend,
    args: &RunArgs,
    config: &BatchRewriteConfig,
    path: &str,
) -> anyhow::Result<()> {
    if args.verbose {
        emit_verbose_metadata(RoutingDecision::ast());
    }

    let plan = backend.plan_batch_rewrites(&config.rewrites, path)?;
    let plan = filter_batch_rewrite_plan(&plan, args)?;

    if !plan.rejected_overlaps.is_empty() {
        eprintln!(
            "[rewrite] {} overlapping edit(s) rejected",
            plan.rejected_overlaps.len()
        );
    }

    if plan.edits.is_empty() {
        if args.diff && args.json {
            let payload = BatchRewriteDiffJson {
                version: plan.version,
                routing_backend: plan.routing_backend,
                routing_reason: plan.routing_reason,
                sidecar_used: plan.sidecar_used,
                plan: &plan,
                diff: String::new(),
            };
            println!("{}", serde_json::to_string_pretty(&payload)?);
            return Ok(());
        }
        if args.diff {
            if !plan.rejected_overlaps.is_empty() {
                eprintln!("[rewrite] no non-overlapping matches found, nothing to diff");
            } else {
                eprintln!("[rewrite] no matches found, nothing to rewrite");
            }
            return Ok(());
        }
        if args.json || (!args.apply && !plan.rejected_overlaps.is_empty()) {
            println!("{}", serde_json::to_string_pretty(&plan)?);
            return Ok(());
        }
        if !plan.rejected_overlaps.is_empty() {
            eprintln!("[rewrite] no non-overlapping edits applied");
        } else {
            eprintln!("[rewrite] no matches found, nothing to rewrite");
        }
        return Ok(());
    }

    if args.diff {
        let diff = plan.generate_diff()?;
        if args.json {
            let payload = BatchRewriteDiffJson {
                version: plan.version,
                routing_backend: plan.routing_backend,
                routing_reason: plan.routing_reason,
                sidecar_used: plan.sidecar_used,
                plan: &plan,
                diff,
            };
            println!("{}", serde_json::to_string_pretty(&payload)?);
        } else {
            print!("{diff}");
        }
        return Ok(());
    }

    if !args.apply {
        println!("{}", serde_json::to_string_pretty(&plan)?);
        return Ok(());
    }

    let files_written = AstBackend::apply_batch_rewrites(&plan)?;
    eprintln!(
        "[rewrite] applied {} edit(s) across {} file(s)",
        plan.edits.len(),
        files_written
    );

    Ok(())
}

pub(crate) fn handle_ast_batch_rewrite_apply(
    backend: &AstBackend,
    args: &RunArgs,
    config: &BatchRewriteConfig,
    path: &str,
) -> anyhow::Result<()> {
    if args.verbose {
        emit_verbose_metadata(RoutingDecision::ast());
    }

    let plan = backend.plan_batch_rewrites(&config.rewrites, path)?;
    let plan = filter_batch_rewrite_plan(&plan, args)?;

    if plan.edits.is_empty() {
        if args.json {
            let payload = BatchApplyVerifyJson {
                version: plan.version,
                routing_backend: plan.routing_backend,
                routing_reason: plan.routing_reason,
                sidecar_used: plan.sidecar_used,
                checkpoint: None,
                audit_manifest: None,
                plan: &plan,
                verification: None,
                validation: None,
                rollback: None,
            };
            println!("{}", serde_json::to_string_pretty(&payload)?);
        } else if !plan.rejected_overlaps.is_empty() {
            eprintln!(
                "[rewrite] {} overlapping edit(s) rejected",
                plan.rejected_overlaps.len()
            );
            eprintln!("[rewrite] no non-overlapping edits applied");
        } else {
            eprintln!("[rewrite] no matches found, nothing to rewrite");
        }
        return Ok(());
    }

    // See the single-rewrite path: target authorization must succeed before apply.
    let mut prepared_audit_manifest = args
        .audit_manifest
        .as_deref()
        .map(prepare_audit_manifest_target)
        .transpose()?;

    let checkpoint = if args.checkpoint {
        let checkpoint = create_checkpoint(path)?;
        if !args.json {
            eprintln!(
                "[checkpoint] created {} ({}, files={})",
                checkpoint.checkpoint_id, checkpoint.mode, checkpoint.file_count
            );
        }
        Some(checkpoint)
    } else {
        None
    };

    let rollback_snapshots =
        if args.lint_cmd.is_some() || args.test_cmd.is_some() || args.audit_manifest.is_some() {
            Some(collect_validation_rollback_snapshots(&plan.edits)?)
        } else {
            None
        };

    let before_hashes = if args.audit_manifest.is_some() {
        Some(collect_pre_apply_hashes(&plan.edits)?)
    } else {
        None
    };

    match rollback_snapshots.as_ref() {
        Some(snapshots) => AstBackend::apply_batch_rewrites_with_targets(
            &plan,
            &retained_validation_targets(snapshots),
        )?,
        None => AstBackend::apply_batch_rewrites(&plan)?,
    };

    if !plan.rejected_overlaps.is_empty() && !args.json {
        eprintln!(
            "[rewrite] {} overlapping edit(s) rejected",
            plan.rejected_overlaps.len()
        );
    }

    if !args.json {
        eprintln!("[rewrite] applied {} edit(s)", plan.edits.len());
    }

    let verification = verify_applied_edits(config.verify || args.verify, args.json, || {
        plan.verify(backend)
    })?;

    let validation = run_post_apply_validation(args, path, &plan.edits);
    if !args.json {
        if let Some(summary) = &validation {
            emit_validation_status(summary);
        }
    }

    let rollback = if let Some(summary) = &validation {
        if !summary.success {
            let rollback = rollback_snapshots
                .as_ref()
                .map(restore_validation_rollback_snapshots);
            if !args.json {
                if let Some(rollback_summary) = &rollback {
                    emit_rollback_status(rollback_summary);
                }
            }
            rollback
        } else {
            None
        }
    } else {
        None
    };

    let audit_manifest = if let Some(audit_manifest_path) = &args.audit_manifest {
        let write_result = write_audit_manifest_for_plan(AuditManifestWriteInput {
            path: audit_manifest_path,
            prepared_target: prepared_audit_manifest
                .take()
                .expect("audit manifest target should be prepared before apply"),
            lang: &args.lang,
            root_path: path,
            edits: &plan.edits,
            plan_total_edits: plan.total_edits,
            checkpoint: checkpoint.as_ref(),
            validation: validation.as_ref(),
            before_hashes: before_hashes
                .as_ref()
                .expect("pre-apply hashes should exist when audit manifest requested"),
            signing_key_path: args.audit_signing_key.as_deref(),
        });
        match write_result {
            Ok(summary) => Some(summary),
            Err(error) => {
                let snapshots = rollback_snapshots
                    .as_ref()
                    .expect("audit manifest apply should retain rollback snapshots");
                if let Err(rollback_error) = restore_after_audit_manifest_failure(snapshots) {
                    return Err(error.context(format!(
                        "audit manifest failed and source rollback also failed: {rollback_error}"
                    )));
                }
                return Err(error.context("audit manifest failed; source edits were rolled back"));
            }
        }
    } else {
        None
    };

    if args.json {
        let payload = BatchApplyVerifyJson {
            version: plan.version,
            routing_backend: plan.routing_backend,
            routing_reason: plan.routing_reason,
            sidecar_used: plan.sidecar_used,
            checkpoint: checkpoint.as_ref(),
            audit_manifest: audit_manifest.as_ref(),
            plan: &plan,
            verification: verification.as_ref(),
            validation: validation.as_ref(),
            rollback: rollback.as_ref(),
        };
        println!("{}", serde_json::to_string_pretty(&payload)?);
    }

    ensure_apply_postconditions(verification.as_ref(), validation.as_ref())
}
