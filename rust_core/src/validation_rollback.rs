use anyhow::Context;
use serde::Serialize;
use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
use std::sync::Arc;
#[cfg(test)]
use tensor_grep_rs::backend_ast::AstBackend;
use tensor_grep_rs::backend_ast::MAX_REWRITE_FILE_BYTES;
use tensor_grep_rs::safe_write::{AnchoredTarget, AtomicPublishError};

#[derive(Debug, Clone, Serialize)]
pub(super) struct ValidationRollbackSummary {
    triggered_by: &'static str,
    success: bool,
    files_restored: Vec<String>,
    errors: Vec<String>,
}

pub(super) struct ValidationRollbackSnapshot {
    path: PathBuf,
    target: Arc<AnchoredTarget>,
    bytes: Vec<u8>,
}

pub(super) fn collect_validation_rollback_snapshots(
    edits: &[tensor_grep_rs::backend_ast::RewriteEdit],
) -> anyhow::Result<BTreeMap<String, ValidationRollbackSnapshot>> {
    let mut snapshots = BTreeMap::new();
    for file in edits
        .iter()
        .map(|edit| edit.file.clone())
        .collect::<std::collections::BTreeSet<_>>()
    {
        let target = tensor_grep_rs::safe_write::open_target_or_mcp_primary(&file)?;
        let bytes = target
            .read_bounded(MAX_REWRITE_FILE_BYTES)
            .with_context(|| {
                format!("failed to read {} for validation rollback", file.display())
            })?;
        snapshots.insert(
            file.to_string_lossy().to_string(),
            ValidationRollbackSnapshot {
                path: file,
                target,
                bytes,
            },
        );
    }
    Ok(snapshots)
}

pub(super) fn retained_validation_targets(
    snapshots: &BTreeMap<String, ValidationRollbackSnapshot>,
) -> HashMap<PathBuf, Arc<AnchoredTarget>> {
    snapshots
        .values()
        .map(|snapshot| (snapshot.path.clone(), Arc::clone(&snapshot.target)))
        .collect()
}

pub(super) fn restore_validation_rollback_snapshots(
    snapshots: &BTreeMap<String, ValidationRollbackSnapshot>,
) -> ValidationRollbackSummary {
    restore_rollback_snapshots(snapshots, "validation")
}

fn restore_rollback_snapshots(
    snapshots: &BTreeMap<String, ValidationRollbackSnapshot>,
    triggered_by: &'static str,
) -> ValidationRollbackSummary {
    restore_rollback_snapshots_with_publisher(snapshots, triggered_by, |target, bytes| {
        target.publish_atomic_preserving_permissions(bytes)
    })
}

fn restore_rollback_snapshots_with_publisher<P>(
    snapshots: &BTreeMap<String, ValidationRollbackSnapshot>,
    triggered_by: &'static str,
    mut publish: P,
) -> ValidationRollbackSummary
where
    P: FnMut(&AnchoredTarget, &[u8]) -> Result<(), AtomicPublishError>,
{
    let mut files_restored = Vec::new();
    let mut errors = Vec::new();

    for (file, snapshot) in snapshots {
        match publish(snapshot.target.as_ref(), &snapshot.bytes) {
            Ok(()) => files_restored.push(file.clone()),
            Err(failure) if failure.published => {
                eprintln!(
                    "warning: rollback restored {file} but durability confirmation failed: {:#}",
                    failure.error
                );
                files_restored.push(file.clone());
            }
            Err(failure) => errors.push(format!("failed to restore {file}: {:#}", failure.error)),
        }
    }

    ValidationRollbackSummary {
        triggered_by,
        success: errors.is_empty(),
        files_restored,
        errors,
    }
}

pub(super) fn restore_after_audit_manifest_failure(
    snapshots: &BTreeMap<String, ValidationRollbackSnapshot>,
) -> anyhow::Result<()> {
    let summary = restore_rollback_snapshots(snapshots, "audit manifest failure");
    emit_rollback_status(&summary);
    if summary.success {
        Ok(())
    } else {
        anyhow::bail!(summary.errors.join("; "))
    }
}

pub(super) fn emit_rollback_status(summary: &ValidationRollbackSummary) {
    if summary.success {
        eprintln!(
            "[rollback] restored {} file(s) after {}",
            summary.files_restored.len(),
            summary.triggered_by,
        );
    } else {
        eprintln!(
            "[rollback] failed to restore {} file(s) after {}",
            summary.errors.len(),
            summary.triggered_by,
        );
    }
}

#[cfg(test)]
#[path = "../tests/validation_rollback/mod.rs"]
mod tests;
