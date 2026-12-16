use super::{
    apply_grouped_edit_files_with_reader, group_edits_by_file, planned_file_sha256_for_file,
    planned_mtime_ns_for_file, rewrite_source_with_edits, sha256_hex, system_time_to_unix_nanos,
    ApplyExecution, OverlapRejection, PerFileRewriteOutcome, RewriteEdit, MAX_REWRITE_FILE_BYTES,
};
use crate::safe_write::AnchoredTarget;
use anyhow::{Context, Result};
use rayon::prelude::*;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;

pub(super) fn apply_edit_set(edits: &[RewriteEdit]) -> Result<usize> {
    let targets = anchor_targets_for_edits(edits)?;
    apply_edit_set_with_targets(edits, &targets)
}

pub(super) fn apply_edit_set_with_targets(
    edits: &[RewriteEdit],
    targets: &HashMap<PathBuf, Arc<AnchoredTarget>>,
) -> Result<usize> {
    let files = group_edits_by_file(edits);
    let validated_sources = validate_and_load_target_sources(&files, targets)?;
    apply_grouped_edit_files_with_reader(
        &files,
        Some(&validated_sources),
        ApplyExecution::Parallel,
        &|file| {
            validated_sources
                .get(file)
                .cloned()
                .with_context(|| format!("missing pre-validated source for {}", file.display()))
        },
        &|file, bytes| {
            let target = targets
                .get(file)
                .with_context(|| format!("no retained rewrite target for {}", file.display()))?;
            target.write_atomic_with_hook(bytes, |_| Ok(()))
        },
    )
}

fn anchor_targets_for_edits(
    edits: &[RewriteEdit],
) -> Result<HashMap<PathBuf, Arc<AnchoredTarget>>> {
    let files = group_edits_by_file(edits);
    let results: Vec<Result<(PathBuf, Arc<AnchoredTarget>)>> = files
        .par_iter()
        .map(|(file, _)| {
            Ok((
                file.to_path_buf(),
                crate::safe_write::open_target_or_mcp_primary(file)?,
            ))
        })
        .collect();
    results.into_iter().collect()
}

fn validate_and_load_target_sources(
    files: &[(&Path, Vec<&RewriteEdit>)],
    targets: &HashMap<PathBuf, Arc<AnchoredTarget>>,
) -> Result<HashMap<PathBuf, String>> {
    let mut seen_identities: HashMap<[String; 2], &Path> = HashMap::with_capacity(files.len());
    for (file, _) in files {
        let target = targets
            .get(*file)
            .with_context(|| format!("no retained rewrite target for {}", file.display()))?;
        let identity = target.authorization_identity().with_context(|| {
            format!(
                "failed to resolve physical file identity for {}",
                file.display()
            )
        })?;
        if let Some(first) = seen_identities.insert(identity, *file) {
            anyhow::bail!(
                "rewrite plan contains aliased paths referring to the same physical file: {} and {}",
                first.display(),
                file.display()
            );
        }
    }
    let results: Vec<Result<(PathBuf, String)>> = files
        .par_iter()
        .map(|(file, edits)| {
            let target = targets
                .get(*file)
                .with_context(|| format!("no retained rewrite target for {}", file.display()))?;
            let source = validate_and_load_target_source(file, edits, target)?;
            Ok(((*file).to_path_buf(), source))
        })
        .collect();
    results.into_iter().collect()
}

pub(super) struct ValidatedPreparedWrite {
    target: Arc<AnchoredTarget>,
    rewritten_bytes: Option<Vec<u8>>,
    valid_edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
}

pub(super) fn validate_prepared_rewrite_file(
    target: Arc<AnchoredTarget>,
    file: PathBuf,
    original_source: String,
    valid_edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
) -> Result<Option<ValidatedPreparedWrite>> {
    if valid_edits.is_empty() && rejected_overlaps.is_empty() {
        return Ok(None);
    }
    let rewritten_bytes = if valid_edits.is_empty() {
        None
    } else {
        let file_edits: Vec<&RewriteEdit> = valid_edits.iter().collect();
        let current_source = validate_and_load_target_source(&file, &file_edits, &target)?;
        if current_source != original_source {
            anyhow::bail!(
                "stale file content changed before write for {}",
                file.display()
            );
        }
        Some(rewrite_source_with_edits(&file, &current_source, &file_edits)?.into_bytes())
    };
    Ok(Some(ValidatedPreparedWrite {
        target,
        rewritten_bytes,
        valid_edits,
        rejected_overlaps,
    }))
}

pub(super) fn write_prepared_rewrite_file(
    validated: Option<ValidatedPreparedWrite>,
) -> Result<Option<PerFileRewriteOutcome>> {
    let Some(validated) = validated else {
        return Ok(None);
    };
    if let Some(bytes) = validated.rewritten_bytes {
        validated.target.write_direct(&bytes)?;
    }
    Ok(Some(PerFileRewriteOutcome {
        edits: validated.valid_edits,
        rejected_overlaps: validated.rejected_overlaps,
    }))
}

#[cfg(test)]
pub(super) fn apply_prepared_rewrite_file(
    target: Arc<AnchoredTarget>,
    file: PathBuf,
    original_source: String,
    valid_edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
) -> Result<Option<PerFileRewriteOutcome>> {
    let validated = validate_prepared_rewrite_file(
        target,
        file,
        original_source,
        valid_edits,
        rejected_overlaps,
    )?;
    write_prepared_rewrite_file(validated)
}

fn validate_and_load_target_source(
    file: &Path,
    edits: &[&RewriteEdit],
    target: &AnchoredTarget,
) -> Result<String> {
    let planned_mtime_ns = planned_mtime_ns_for_file(file, edits)?;
    let modified = target
        .metadata()
        .with_context(|| format!("failed to read metadata for {}", file.display()))?
        .modified()
        .with_context(|| format!("failed to read modified time for {}", file.display()))?;
    let current_mtime_ns = system_time_to_unix_nanos(file, modified)?;
    if current_mtime_ns != planned_mtime_ns {
        anyhow::bail!(
            "stale file modified since planning: {} (planned mtime ns {}, current mtime ns {})",
            file.display(),
            planned_mtime_ns,
            current_mtime_ns
        );
    }

    let bytes = target
        .read_bounded(MAX_REWRITE_FILE_BYTES)
        .with_context(|| {
            format!(
                "failed to read {} through its retained target",
                file.display()
            )
        })?;
    if let Some(expected_digest) = planned_file_sha256_for_file(file, edits)? {
        let actual_digest = sha256_hex(&bytes);
        if actual_digest != expected_digest {
            anyhow::bail!(
                "stale file content digest mismatch for {}: expected sha256 {}, found {}",
                file.display(),
                expected_digest,
                actual_digest
            );
        }
    }
    let source = String::from_utf8(bytes)
        .map_err(|error| anyhow::anyhow!("invalid UTF-8 in {}: {error}", file.display()))?;
    let _ = rewrite_source_with_edits(file, &source, edits)?;
    Ok(source)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::tempdir;

    #[test]
    fn apply_prepared_rewrite_file_refuses_late_same_mtime_modification() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("late.py");
        let original = "x = foo()\n";
        fs::write(&file, original).unwrap();
        let orig_mtime = fs::metadata(&file).unwrap().modified().unwrap();
        let planned_mtime_ns = system_time_to_unix_nanos(&file, orig_mtime).unwrap();
        let planned_digest = sha256_hex(original.as_bytes());
        let target = crate::safe_write::open_target_or_mcp_primary(&file).unwrap();

        fs::write(&file, "x = bar()\n").unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&file)
            .unwrap()
            .set_modified(orig_mtime)
            .unwrap();
        assert_eq!(fs::metadata(&file).unwrap().modified().unwrap(), orig_mtime);

        let edit = RewriteEdit {
            id: "e0000:late.py:4-9".to_string(),
            file: file.clone(),
            planned_mtime_ns,
            planned_file_sha256: Some(planned_digest),
            line: 1,
            byte_range: 4..9,
            original_text: "foo()".to_string(),
            replacement_text: "baz()".to_string(),
            metavar_env: HashMap::new(),
        };

        let error = apply_prepared_rewrite_file(
            target,
            file.clone(),
            original.to_string(),
            vec![edit],
            Vec::new(),
        )
        .err()
        .expect("late same-mtime modification must fail closed");
        let message = format!("{error:#}");
        assert!(
            message.contains("digest mismatch") || message.contains("stale"),
            "unexpected error: {message}"
        );
        assert_eq!(fs::read_to_string(&file).unwrap(), "x = bar()\n");
    }

    #[test]
    fn validate_and_load_target_sources_rejects_inconsistent_digests() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("a.py");
        let original = "x = foo()\ny = foo()\n";
        fs::write(&file, original).unwrap();
        let orig_mtime = fs::metadata(&file).unwrap().modified().unwrap();
        let planned_mtime_ns = system_time_to_unix_nanos(&file, orig_mtime).unwrap();
        let target = crate::safe_write::open_target_or_mcp_primary(&file).unwrap();
        let targets = HashMap::from([(file.clone(), target)]);

        let edits = vec![
            RewriteEdit {
                id: "e0000".to_string(),
                file: file.clone(),
                planned_mtime_ns,
                planned_file_sha256: Some(sha256_hex(original.as_bytes())),
                line: 1,
                byte_range: 4..9,
                original_text: "foo()".to_string(),
                replacement_text: "baz()".to_string(),
                metavar_env: HashMap::new(),
            },
            RewriteEdit {
                id: "e0001".to_string(),
                file: file.clone(),
                planned_mtime_ns,
                planned_file_sha256: Some("0".repeat(64)),
                line: 2,
                byte_range: 14..19,
                original_text: "foo()".to_string(),
                replacement_text: "baz()".to_string(),
                metavar_env: HashMap::new(),
            },
        ];
        let grouped = group_edits_by_file(&edits);
        let error = validate_and_load_target_sources(&grouped, &targets)
            .expect_err("inconsistent file digests on the same file must fail closed");
        assert!(format!("{error:#}").contains("inconsistent planned file SHA-256"));
    }
}
