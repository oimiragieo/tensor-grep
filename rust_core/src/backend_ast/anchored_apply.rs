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
        // An atomic replace would split the link, so refuse like the in-place write does.
        target.require_single_link()?;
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

pub(super) struct ValidatedPreparedRewriteFile {
    file: PathBuf,
    original_sha256: String,
    original_mtime_ns: u64,
    rewritten_bytes: Option<Vec<u8>>,
    valid_edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
}

pub(super) fn validate_prepared_rewrite_file(
    file: PathBuf,
    original_source: String,
    original_sha256: String,
    original_mtime_ns: u64,
    valid_edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
) -> Result<Option<ValidatedPreparedRewriteFile>> {
    if valid_edits.is_empty() && rejected_overlaps.is_empty() {
        return Ok(None);
    }
    let rewritten_bytes = if valid_edits.is_empty() {
        None
    } else {
        let file_edits: Vec<&RewriteEdit> = valid_edits.iter().collect();
        let target = crate::safe_write::open_target_or_mcp_primary(&file)?;
        let current_source = validate_and_load_target_source(&file, &file_edits, &target)?;
        drop(target);
        if current_source != original_source {
            anyhow::bail!(
                "stale file content changed before write for {}",
                file.display()
            );
        }
        if sha256_hex(current_source.as_bytes()) != original_sha256 {
            anyhow::bail!(
                "stale file content digest mismatch for {}: expected sha256 {}",
                file.display(),
                original_sha256
            );
        }
        if planned_mtime_ns_for_file(&file, &file_edits)? != original_mtime_ns {
            anyhow::bail!("inconsistent planned mtime metadata for {}", file.display());
        }
        Some(rewrite_source_with_edits(&file, &current_source, &file_edits)?.into_bytes())
    };
    Ok(Some(ValidatedPreparedRewriteFile {
        file,
        original_sha256,
        original_mtime_ns,
        rewritten_bytes,
        valid_edits,
        rejected_overlaps,
    }))
}

pub(super) fn write_prepared_rewrite_file(
    validated: Option<ValidatedPreparedRewriteFile>,
) -> Result<Option<PerFileRewriteOutcome>> {
    let Some(validated) = validated else {
        return Ok(None);
    };
    if let Some(bytes) = validated.rewritten_bytes {
        let target = crate::safe_write::open_target_or_mcp_primary(&validated.file)?;
        let _ = read_verified_target_bytes(
            &validated.file,
            &target,
            validated.original_mtime_ns,
            Some(&validated.original_sha256),
        )?;
        target.write_direct(&bytes)?;
        drop(target);
    }
    Ok(Some(PerFileRewriteOutcome {
        edits: validated.valid_edits,
        rejected_overlaps: validated.rejected_overlaps,
    }))
}

#[cfg(test)]
pub(super) fn apply_prepared_rewrite_file(
    file: PathBuf,
    original_source: String,
    original_sha256: String,
    original_mtime_ns: u64,
    valid_edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
) -> Result<Option<PerFileRewriteOutcome>> {
    let validated = validate_prepared_rewrite_file(
        file,
        original_source,
        original_sha256,
        original_mtime_ns,
        valid_edits,
        rejected_overlaps,
    )?;
    write_prepared_rewrite_file(validated)
}

fn read_verified_target_bytes(
    file: &Path,
    target: &AnchoredTarget,
    expected_mtime_ns: u64,
    expected_sha256: Option<&str>,
) -> Result<Vec<u8>> {
    let modified = target
        .metadata()
        .with_context(|| format!("failed to read metadata for {}", file.display()))?
        .modified()
        .with_context(|| format!("failed to read modified time for {}", file.display()))?;
    let current_mtime_ns = system_time_to_unix_nanos(file, modified)?;
    if current_mtime_ns != expected_mtime_ns {
        anyhow::bail!(
            "stale file modified since planning: {} (planned mtime ns {}, current mtime ns {})",
            file.display(),
            expected_mtime_ns,
            current_mtime_ns
        );
    }

    let bytes = target
        .read_bounded(MAX_REWRITE_FILE_BYTES)
        .with_context(|| {
            format!(
                "failed to read {} through its anchored target",
                file.display()
            )
        })?;
    if let Some(expected_digest) = expected_sha256 {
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
    Ok(bytes)
}

fn validate_and_load_target_source(
    file: &Path,
    edits: &[&RewriteEdit],
    target: &AnchoredTarget,
) -> Result<String> {
    let planned_mtime_ns = planned_mtime_ns_for_file(file, edits)?;
    let expected_digest = planned_file_sha256_for_file(file, edits)?;
    let bytes = read_verified_target_bytes(file, target, planned_mtime_ns, expected_digest)?;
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
            planned_file_sha256: Some(planned_digest.clone()),
            expected_file_sha256: None,
            line: 1,
            byte_range: 4..9,
            original_text: "foo()".to_string(),
            replacement_text: "baz()".to_string(),
            metavar_env: HashMap::new(),
        };

        let error = apply_prepared_rewrite_file(
            file.clone(),
            original.to_string(),
            planned_digest,
            planned_mtime_ns,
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
    fn validate_prepared_rewrite_file_releases_handles_and_write_revalidates_after_validation() {
        let dir = tempdir().unwrap();
        let sub_keep = dir.path().join("sub_keep");
        let sub_gone = dir.path().join("sub_gone");
        fs::create_dir_all(&sub_keep).unwrap();
        fs::create_dir_all(&sub_gone).unwrap();

        let keep_file = sub_keep.join("late.py");
        let gone_file = sub_gone.join("gone.py");
        let original = "x = foo()\n";
        fs::write(&keep_file, original).unwrap();
        fs::write(&gone_file, original).unwrap();

        let keep_mtime = fs::metadata(&keep_file).unwrap().modified().unwrap();
        let keep_mtime_ns = system_time_to_unix_nanos(&keep_file, keep_mtime).unwrap();
        let gone_mtime = fs::metadata(&gone_file).unwrap().modified().unwrap();
        let gone_mtime_ns = system_time_to_unix_nanos(&gone_file, gone_mtime).unwrap();
        let planned_digest = sha256_hex(original.as_bytes());

        let keep_edit = RewriteEdit {
            id: "e0000:late.py:4-9".to_string(),
            file: keep_file.clone(),
            planned_mtime_ns: keep_mtime_ns,
            planned_file_sha256: Some(planned_digest.clone()),
            expected_file_sha256: None,
            line: 1,
            byte_range: 4..9,
            original_text: "foo()".to_string(),
            replacement_text: "baz()".to_string(),
            metavar_env: HashMap::new(),
        };
        let gone_edit = RewriteEdit {
            id: "e0001:gone.py:4-9".to_string(),
            file: gone_file.clone(),
            planned_mtime_ns: gone_mtime_ns,
            planned_file_sha256: Some(planned_digest.clone()),
            expected_file_sha256: None,
            line: 1,
            byte_range: 4..9,
            original_text: "foo()".to_string(),
            replacement_text: "baz()".to_string(),
            metavar_env: HashMap::new(),
        };

        let validated_keep = validate_prepared_rewrite_file(
            keep_file.clone(),
            original.to_string(),
            planned_digest.clone(),
            keep_mtime_ns,
            vec![keep_edit],
            Vec::new(),
        )
        .unwrap();
        let validated_gone = validate_prepared_rewrite_file(
            gone_file.clone(),
            original.to_string(),
            planned_digest,
            gone_mtime_ns,
            vec![gone_edit],
            Vec::new(),
        )
        .unwrap();

        // Both ValidatedPreparedRewriteFile values remain live while we replace sub_gone and mutate
        // keep_file with the original mtime, proving no AnchoredTarget / directory handle is held.
        fs::remove_dir_all(&sub_gone).unwrap();
        fs::create_dir_all(&sub_gone).unwrap();
        fs::write(&gone_file, "x = replaced()\n").unwrap();

        fs::write(&keep_file, "x = bar()\n").unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&keep_file)
            .unwrap()
            .set_modified(keep_mtime)
            .unwrap();
        assert_eq!(
            fs::metadata(&keep_file).unwrap().modified().unwrap(),
            keep_mtime
        );

        let keep_err = write_prepared_rewrite_file(validated_keep)
            .err()
            .expect("same-mtime mutation after validate must fail closed before write");
        assert!(
            format!("{keep_err:#}").contains("digest mismatch"),
            "unexpected keep_err: {keep_err:#}"
        );
        assert_eq!(fs::read_to_string(&keep_file).unwrap(), "x = bar()\n");

        let gone_err = write_prepared_rewrite_file(validated_gone)
            .err()
            .expect("replaced file/directory after validate must fail closed before write");
        let gone_msg = format!("{gone_err:#}");
        assert!(
            gone_msg.contains("stale") || gone_msg.contains("digest mismatch"),
            "unexpected gone_err: {gone_msg}"
        );
        assert_eq!(fs::read_to_string(&gone_file).unwrap(), "x = replaced()\n");
    }

    #[test]
    fn plan_and_apply_rewrites_many_nested_files_cleanly() {
        let dir = tempdir().unwrap();
        let mut py_files = Vec::new();
        let mut js_files = Vec::new();
        for idx in 0..48 {
            let py_dir = dir.path().join(format!("py_{idx:02}")).join("nested");
            let js_dir = dir.path().join(format!("js_{idx:02}")).join("nested");
            fs::create_dir_all(&py_dir).unwrap();
            fs::create_dir_all(&js_dir).unwrap();
            let py_file = py_dir.join("mod.py");
            let js_file = js_dir.join("mod.js");
            fs::write(&py_file, "value = foo()\n").unwrap();
            fs::write(&js_file, "const value = foo();\n").unwrap();
            py_files.push(py_file);
            js_files.push(js_file);
        }

        let backend = super::super::AstBackend::new();
        let single_plan = backend
            .plan_and_apply("foo()", "bar()", "python", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(single_plan.total_edits, 48);
        for py_file in &py_files {
            assert_eq!(fs::read_to_string(py_file).unwrap(), "value = bar()\n");
        }

        let rules = vec![
            super::super::BatchRewriteRule {
                pattern: "bar()".to_string(),
                replacement: "baz()".to_string(),
                lang: "python".to_string(),
            },
            super::super::BatchRewriteRule {
                pattern: "foo()".to_string(),
                replacement: "qux()".to_string(),
                lang: "javascript".to_string(),
            },
        ];
        let batch_plan = backend
            .plan_and_apply_batch(&rules, dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(batch_plan.total_edits, 96);
        for py_file in &py_files {
            assert_eq!(fs::read_to_string(py_file).unwrap(), "value = baz()\n");
        }
        for js_file in &js_files {
            assert_eq!(
                fs::read_to_string(js_file).unwrap(),
                "const value = qux();\n"
            );
        }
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
                expected_file_sha256: None,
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
                expected_file_sha256: None,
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
