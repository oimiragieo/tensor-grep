#![allow(unused_imports)]
use super::*;
use ast_grep_core::{matcher::PatternNode, meta_var::MetaVarEnv, Doc, MatchStrictness, Matcher};
use sha2::{Digest, Sha256};
use std::borrow::Cow;

pub(super) fn sha256_hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

pub(super) fn ensure_rewrite_file_within_size_limit(file: &Path, file_len: u64) -> Result<()> {
    if file_len > MAX_REWRITE_FILE_BYTES {
        anyhow::bail!(
            "rewrite refused: file {} ({} bytes) exceeds {} byte rewrite limit",
            file.display(),
            file_len,
            MAX_REWRITE_FILE_BYTES
        );
    }
    Ok(())
}

pub(super) fn ensure_rewrite_files_within_size_limit(files: &[PathBuf]) -> Result<()> {
    let results: Vec<Result<()>> = files
        .par_iter()
        .map(|file| {
            let target = crate::safe_write::open_target_or_mcp_primary(file)?;
            let file_len = target
                .metadata()
                .with_context(|| format!("failed to read metadata for {}", file.display()))?
                .len();
            ensure_rewrite_file_within_size_limit(file, file_len)
        })
        .collect();
    for result in results {
        result?;
    }
    Ok(())
}

/// A file that was not planned because it cannot be parsed.
#[derive(Debug)]
struct Utf16Source(PathBuf);

impl std::fmt::Display for Utf16Source {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "UTF-16 source file {}", self.0.display())
    }
}

impl std::error::Error for Utf16Source {}

/// Set on a plan that left files out, so that it is not taken for the whole answer.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct UnparsedFiles {
    pub result_incomplete: bool,
    pub incomplete_reason_class: &'static str,
    pub unparsed_files: Vec<PathBuf>,
}

impl UnparsedFiles {
    /// Take the UTF-16 files out of the planning results; any other error still stops the run.
    pub(super) fn split<T>(
        results: Vec<Result<Option<T>>>,
        unparsed: &mut Vec<PathBuf>,
    ) -> Result<Vec<T>> {
        let mut planned = Vec::new();
        for result in results {
            match result {
                Ok(file) => planned.extend(file),
                Err(err) => unparsed.push(err.downcast::<Utf16Source>()?.0),
            }
        }
        Ok(planned)
    }

    pub(super) fn from_paths(mut unparsed_files: Vec<PathBuf>) -> Option<Self> {
        unparsed_files.sort();
        unparsed_files.dedup();
        (!unparsed_files.is_empty()).then_some(Self {
            result_incomplete: true,
            incomplete_reason_class: "unreadable_path",
            unparsed_files,
        })
    }

    fn names(&self) -> String {
        const SHOWN: usize = 20;
        let mut names: Vec<String> = self
            .unparsed_files
            .iter()
            .take(SHOWN)
            .map(|path| path.display().to_string())
            .collect();
        if self.unparsed_files.len() > SHOWN {
            names.push(format!("{} more", self.unparsed_files.len() - SHOWN));
        }
        names.join(", ")
    }

    pub fn warning(&self) -> String {
        format!(
            "tg: {} UTF-16 source file(s) are not part of this rewrite: {}",
            self.unparsed_files.len(),
            self.names()
        )
    }

    /// An apply changes every file or none.
    pub fn refuse_apply(unparsed: &Option<Self>) -> Result<()> {
        match unparsed {
            None => Ok(()),
            Some(files) => anyhow::bail!(
                "refusing to apply, nothing was changed: {} UTF-16 source file(s) cannot be \
                 rewritten: {}. Re-encode them as UTF-8, or exclude them by listing them in a \
                 .ignore file in the searched folder",
                files.unparsed_files.len(),
                files.names()
            ),
        }
    }
}

pub(super) fn load_rewrite_source(
    file: &Path,
    target: &crate::safe_write::AnchoredTarget,
) -> Result<Option<RewriteSource>> {
    let metadata = target
        .metadata()
        .with_context(|| format!("failed to read metadata for {}", file.display()))?;
    let file_len = metadata.len();
    let planned_mtime_ns = metadata
        .modified()
        .with_context(|| format!("failed to read modified time for {}", file.display()))
        .and_then(|modified| system_time_to_unix_nanos(file, modified))?;

    ensure_rewrite_file_within_size_limit(file, file_len)?;

    let bytes = target
        .read_bounded(MAX_REWRITE_FILE_BYTES)
        .with_context(|| format!("failed to read source file {}", file.display()))?;
    // Before the binary test: UTF-16 text is full of NUL bytes.
    if super::has_utf16_bom(&bytes) {
        return Err(Utf16Source(file.to_path_buf()).into());
    }
    if has_binary_bytes(&bytes) {
        return Ok(None);
    }
    let planned_file_sha256 = sha256_hex(&bytes);
    let original_source = String::from_utf8(bytes)
        .map_err(|e| anyhow::anyhow!("invalid UTF-8 in {}: {e}", file.display()))?;
    let bom_len = usize::from(original_source.as_bytes().starts_with(UTF8_BOM)) * UTF8_BOM.len();

    Ok(Some(RewriteSource {
        bom_len,
        original_source,
        planned_mtime_ns,
        planned_file_sha256,
    }))
}

const TAIL: &str = "__tg_tail";

/// Appends `$$$__tg_tail` to the node reached by following the last child `depth` times.
fn push_tail_capture(goal: &mut PatternNode, depth: usize) {
    if let PatternNode::Internal { children, .. } = goal {
        match children.last_mut() {
            Some(last) if depth > 0 => push_tail_capture(last, depth - 1),
            _ => children.push(PatternNode::MetaVar {
                meta_var: MetaVariable::MultiCapture(TAIL.to_string()),
            }),
        }
    }
}

/// The span of `matched` that `pattern` named. Upstream `get_match_len` re-runs the matcher
/// without captures and gets `$$$` spans wrong, so ask the real matcher which trailing
/// children it skipped, one level of the pattern's right spine at a time.
// shortcut: probe patterns are rebuilt per match; build them once if a profile ever shows it.
pub(super) fn matched_span<D: Doc>(
    file: &Path,
    pattern: &Pattern,
    matched: &NodeMatch<'_, D>,
) -> Result<Range<usize>> {
    anyhow::ensure!(
        matches!(pattern.strictness, MatchStrictness::Smart),
        "rewrite refused: matched-span computation supports only smart strictness"
    );
    let node = matched.get_node();
    let failed = || {
        anyhow::anyhow!(
            "rewrite refused: could not determine the span the pattern matched in {} at byte {}",
            file.display(),
            node.range().start
        )
    };
    let mut cur = node.clone();
    let mut goal = &pattern.node;
    let mut depth = 0;
    let end = loop {
        let PatternNode::Internal { children, .. } = goal else {
            break cur.range().end;
        };
        let Some(next) = children.last() else {
            break cur.range().end;
        };
        if matches!(
            children.iter().rev().find(|child| !child.is_trivial()),
            Some(PatternNode::MetaVar {
                meta_var: MetaVariable::Multiple | MetaVariable::MultiCapture(_)
            })
        ) {
            break cur
                .children()
                .last()
                .map_or(cur.range().end, |c| c.range().end);
        }
        let mut probe = pattern.clone();
        push_tail_capture(&mut probe.node, depth);
        let mut env = Cow::Owned(MetaVarEnv::new());
        let tail = probe
            .match_node_with_env(node.clone(), &mut env)
            .map(|_| env.get_multiple_matches(TAIL))
            .unwrap_or_default();
        // A failed probe can move an outer `$$$` to a later sibling: its tail is not ours.
        let trailing = tail.first().filter(|first| {
            first
                .parent()
                .is_some_and(|p| p.node_id() == cur.node_id() && p.range() == cur.range())
        });
        let last = match trailing {
            Some(first) => first.prev(),
            None => cur.children().last(),
        }
        .ok_or_else(failed)?;
        if !matches!(next, PatternNode::Internal { .. }) {
            break last.range().end;
        }
        cur = last;
        goal = next;
        depth += 1;
    };
    let range = node.range();
    if end < range.start || end > range.end {
        return Err(failed());
    }
    Ok(range.start..end)
}

pub(super) fn ensure_valid_utf8_range(
    source: &str,
    file: &Path,
    byte_range: &Range<usize>,
) -> Result<()> {
    if byte_range.start > byte_range.end || byte_range.end > source.len() {
        anyhow::bail!(
            "rewrite byte range {:?} is out of bounds for {} (len {})",
            byte_range,
            file.display(),
            source.len()
        );
    }

    if !source.is_char_boundary(byte_range.start) || !source.is_char_boundary(byte_range.end) {
        anyhow::bail!(
            "rewrite byte range {:?} does not align to UTF-8 boundaries in {}",
            byte_range,
            file.display()
        );
    }

    Ok(())
}

pub(super) fn rewrite_source_with_edits(
    file: &Path,
    original: &str,
    edits: &[&RewriteEdit],
) -> Result<String> {
    let mut result = String::with_capacity(original.len());
    let mut cursor = 0usize;
    for edit in edits {
        ensure_valid_utf8_range(original, file, &edit.byte_range)?;
        if edit.byte_range.start < cursor {
            anyhow::bail!(
                "overlapping edit in {}: byte {} < cursor {}",
                file.display(),
                edit.byte_range.start,
                cursor
            );
        }
        let actual_slice = &original[edit.byte_range.start..edit.byte_range.end];
        if actual_slice != edit.original_text.as_str() {
            anyhow::bail!(
                "stale file content mismatch in {} at byte range {:?}: expected {:?}, found {:?}",
                file.display(),
                edit.byte_range,
                edit.original_text,
                actual_slice
            );
        }
        result.push_str(&original[cursor..edit.byte_range.start]);
        result.push_str(&edit.replacement_text);
        cursor = edit.byte_range.end;
    }
    result.push_str(&original[cursor..]);
    Ok(result)
}

pub(super) fn apply_edit_set(edits: &[RewriteEdit]) -> Result<usize> {
    anchored_apply::apply_edit_set(edits)
}

#[cfg(test)]
pub(super) fn apply_edit_set_with_writer<W>(
    edits: &[RewriteEdit],
    original_sources: Option<&HashMap<PathBuf, String>>,
    execution: ApplyExecution,
    write_file: &W,
) -> Result<usize>
where
    W: Fn(&Path, &[u8]) -> Result<()> + Sync,
{
    let files = group_edits_by_file(edits);
    ensure_files_not_stale(&files)?;

    apply_grouped_edit_files_with_reader(
        &files,
        original_sources,
        execution,
        &|file| {
            std::fs::read_to_string(file)
                .with_context(|| format!("failed to read {}", file.display()))
        },
        write_file,
    )
}

pub(super) fn apply_grouped_edit_files_with_reader<R, W>(
    files: &[(&Path, Vec<&RewriteEdit>)],
    original_sources: Option<&HashMap<PathBuf, String>>,
    execution: ApplyExecution,
    read_source: &R,
    write_file: &W,
) -> Result<usize>
where
    R: Fn(&Path) -> Result<String> + Sync,
    W: Fn(&Path, &[u8]) -> Result<()> + Sync,
{
    let apply_file = |(file, file_edits): &(&Path, Vec<&RewriteEdit>)| {
        let original_source = original_sources
            .and_then(|sources| sources.get(*file))
            .map(String::as_str);
        apply_edits_to_file_with_reader(file, file_edits, original_source, read_source, write_file)
    };

    match execution {
        ApplyExecution::Parallel => {
            let outcomes: Vec<(PathBuf, Result<()>)> = files
                .par_iter()
                .map(|item| (item.0.to_path_buf(), apply_file(item)))
                .collect();
            Ok(partition_apply_results(outcomes, |_| true)?.len())
        }
        #[cfg(test)]
        ApplyExecution::Sequential => {
            for file in files {
                apply_file(file)?;
            }
            Ok(files.len())
        }
    }
}

pub(super) fn populate_expected_file_sha256(
    edits: &mut [RewriteEdit],
    original_sources: &HashMap<PathBuf, String>,
) -> Result<()> {
    let mut file_indices: BTreeMap<PathBuf, Vec<usize>> = BTreeMap::new();
    for (idx, edit) in edits.iter().enumerate() {
        file_indices.entry(edit.file.clone()).or_default().push(idx);
    }
    for (file, indices) in file_indices {
        let Some(original) = original_sources.get(&file) else {
            continue;
        };
        let file_edits: Vec<&RewriteEdit> = indices.iter().map(|&idx| &edits[idx]).collect();
        let expected = rewrite_source_with_edits(&file, original, &file_edits)?;
        let digest = sha256_hex(expected.as_bytes());
        for idx in indices {
            edits[idx].expected_file_sha256 = Some(digest.clone());
        }
    }
    Ok(())
}

pub fn refresh_expected_file_sha256(
    edits: &mut [RewriteEdit],
    files: &std::collections::BTreeSet<PathBuf>,
) -> Result<()> {
    let mut original_sources = HashMap::with_capacity(files.len());
    for file in files {
        let content = crate::safe_write::read_utf8_regular_file(file, MAX_REWRITE_FILE_BYTES)
            .with_context(|| format!("failed to read {}", file.display()))?;
        original_sources.insert(file.clone(), content);
    }
    populate_expected_file_sha256(edits, &original_sources)
}

pub fn refresh_filtered_expected_sha256(
    original: &[RewriteEdit],
    filtered: &mut [RewriteEdit],
) -> Result<()> {
    let mut original_counts: std::collections::BTreeMap<&std::path::Path, usize> =
        std::collections::BTreeMap::new();
    for edit in original {
        *original_counts.entry(edit.file.as_path()).or_default() += 1;
    }
    let mut filtered_counts: std::collections::BTreeMap<&std::path::Path, usize> =
        std::collections::BTreeMap::new();
    for edit in filtered.iter() {
        *filtered_counts.entry(edit.file.as_path()).or_default() += 1;
    }
    let affected: std::collections::BTreeSet<PathBuf> = filtered
        .iter()
        .filter(|edit| {
            edit.expected_file_sha256.is_some()
                && filtered_counts.get(edit.file.as_path())
                    != original_counts.get(edit.file.as_path())
        })
        .map(|edit| edit.file.clone())
        .collect();
    if affected.is_empty() {
        return Ok(());
    }
    refresh_expected_file_sha256(filtered, &affected)
}

pub(super) fn verify_rewrite_edits(edits: &[RewriteEdit]) -> Result<VerifyResult> {
    let mut mismatches = Vec::new();
    let mut verified = 0usize;

    for (file, file_edits) in group_edits_by_file(edits) {
        let content = crate::safe_write::read_utf8_regular_file(file, MAX_REWRITE_FILE_BYTES)
            .with_context(|| format!("verify: failed to read {}", file.display()))?;
        let content_bytes = content.as_bytes();

        let expected_sha256 = expected_file_sha256_for_file(file, &file_edits)?;
        let actual_sha256 = expected_sha256.map(|_| sha256_hex(content_bytes));
        if let (Some(expected_digest), Some(actual_digest)) =
            (expected_sha256, actual_sha256.as_deref())
        {
            if actual_digest == expected_digest {
                verified += file_edits.len();
                continue;
            }
        }

        let file_verified_start = verified;
        let file_mismatch_start = mismatches.len();
        let mut byte_offset_delta: i128 = 0;

        for edit in &file_edits {
            let signed_start = (edit.byte_range.start as i128).checked_add(byte_offset_delta);
            let adjusted_range = signed_start
                .and_then(|start| usize::try_from(start).ok())
                .and_then(|start| {
                    start
                        .checked_add(edit.replacement_text.len())
                        .map(|end| (start, end))
                });

            match adjusted_range.and_then(|(start, end)| content_bytes.get(start..end)) {
                Some(actual_bytes) if actual_bytes == edit.replacement_text.as_bytes() => {
                    verified += 1;
                }
                Some(actual_bytes) => {
                    mismatches.push(VerifyMismatch {
                        edit_id: edit.id.clone(),
                        file: edit.file.clone(),
                        line: edit.line,
                        expected: edit.replacement_text.clone(),
                        actual: String::from_utf8_lossy(actual_bytes).into_owned(),
                    });
                }
                None => {
                    let expected_end = adjusted_range
                        .map(|(_, end)| end.to_string())
                        .unwrap_or_else(|| {
                            signed_start
                                .and_then(|start| {
                                    start.checked_add(edit.replacement_text.len() as i128)
                                })
                                .map(|end| end.to_string())
                                .unwrap_or_else(|| "overflow".to_string())
                        });
                    mismatches.push(VerifyMismatch {
                        edit_id: edit.id.clone(),
                        file: edit.file.clone(),
                        line: edit.line,
                        expected: edit.replacement_text.clone(),
                        actual: format!(
                            "<out of bounds: file len {}, expected end {}>",
                            content_bytes.len(),
                            expected_end
                        ),
                    });
                }
            }

            let edit_delta: i128 =
                (edit.replacement_text.len() as i128) - (edit.byte_range.len() as i128);
            byte_offset_delta = byte_offset_delta.saturating_add(edit_delta);
        }

        // Full-content digest mismatch with all slice checks passing (e.g. an unapplied
        // shortening or deletion such as `foo()` -> `foo` or `foo()` -> ``).
        if let (Some(expected_digest), Some(actual_digest)) =
            (expected_sha256, actual_sha256.as_deref())
        {
            if mismatches.len() == file_mismatch_start {
                verified = file_verified_start;
                for edit in file_edits {
                    mismatches.push(VerifyMismatch {
                        edit_id: edit.id.clone(),
                        file: edit.file.clone(),
                        line: edit.line,
                        expected: format!("sha256:{expected_digest}"),
                        actual: format!("sha256:{actual_digest}"),
                    });
                }
            }
        }
    }

    Ok(VerifyResult {
        total_edits: edits.len(),
        verified,
        mismatches,
    })
}

/// A header name as git writes it: C-quoted if it holds a control character, `"` or `\`, and
/// ended by a tab if it holds a space.
fn diff_header_name(side: &str, path: &str) -> String {
    let name = format!("{side}/{path}");
    if !name
        .chars()
        .any(|c| c.is_ascii_control() || c == '"' || c == '\\')
    {
        let end = if name.contains(' ') { "\t" } else { "" };
        return name + end;
    }
    let escaped: String = name
        .chars()
        .map(|c| match c {
            '\t' => "\\t".to_string(),
            '\n' => "\\n".to_string(),
            '\r' => "\\r".to_string(),
            '"' | '\\' => format!("\\{c}"),
            c if c.is_ascii_control() => format!("\\{:03o}", u32::from(c)),
            c => c.to_string(),
        })
        .collect();
    format!("\"{escaped}\"")
}

/// The file as `git apply` reads it: relative to the current folder, without `.` or `..`, with `/`.
/// A file outside the current folder keeps its full name, which `git apply` refuses.
fn diff_header_path(file: &Path) -> String {
    // `..` is resolved on disk, not by dropping the name before it, which may be a link.
    let has_parent = file
        .components()
        .any(|c| c == std::path::Component::ParentDir);
    let below_current_dir = (file.is_absolute() || has_parent)
        .then(std::env::current_dir)
        .and_then(|cwd| {
            let cwd = cwd.ok()?;
            if let Some(rest) = file.strip_prefix(&cwd).ok().filter(|_| !has_parent) {
                return Some(rest.to_path_buf());
            }
            // The same folder can be spelled two ways (letter case, short names).
            let (file, cwd) = (file.canonicalize().ok()?, cwd.canonicalize().ok()?);
            file.strip_prefix(cwd).ok().map(Path::to_path_buf)
        });
    let shown: PathBuf = below_current_dir
        .as_deref()
        .unwrap_or(file)
        .components()
        .filter(|part| !matches!(part, std::path::Component::CurDir))
        .collect();
    let shown = shown.display().to_string();
    // A backslash is an ordinary name character outside Windows.
    if cfg!(windows) {
        shown.replace('\\', "/")
    } else {
        shown
    }
}

pub(super) fn generate_diff_for_edits(edits: &[RewriteEdit]) -> Result<String> {
    let mut output = String::new();
    for (file, file_edits) in group_edits_by_file(edits) {
        let original = crate::safe_write::read_utf8_regular_file(file, MAX_REWRITE_FILE_BYTES)
            .with_context(|| format!("failed to read {}", file.display()))?;
        let rewritten = rewrite_source_with_edits(file, &original, &file_edits)?;

        let orig_lines = split_diff_lines(&original);
        let new_lines = split_diff_lines(&rewritten);

        let display_path = diff_header_path(file);
        let (old, new) = (
            diff_header_name("a", &display_path),
            diff_header_name("b", &display_path),
        );
        output.push_str(&format!("--- {old}\n+++ {new}\n"));
        emit_unified_hunks(&orig_lines, &new_lines, 3, &mut output);
    }

    Ok(output)
}

#[cfg(test)]
pub(super) fn ensure_files_not_stale(files: &[(&Path, Vec<&RewriteEdit>)]) -> Result<()> {
    let results: Vec<Result<()>> = files
        .par_iter()
        .map(|(file, file_edits)| ensure_file_not_stale(file, file_edits))
        .collect();

    for result in results {
        result?;
    }

    Ok(())
}

#[cfg(test)]
pub(super) fn ensure_file_not_stale(file: &Path, edits: &[&RewriteEdit]) -> Result<()> {
    let planned_mtime_ns = planned_mtime_ns_for_file(file, edits)?;
    let current_mtime_ns = file_mtime_ns(file)?;

    if current_mtime_ns != planned_mtime_ns {
        anyhow::bail!(
            "stale file modified since planning: {} (planned mtime ns {}, current mtime ns {})",
            file.display(),
            planned_mtime_ns,
            current_mtime_ns
        );
    }

    Ok(())
}

pub(super) fn planned_mtime_ns_for_file(file: &Path, edits: &[&RewriteEdit]) -> Result<u64> {
    let first = edits
        .first()
        .with_context(|| format!("no edits supplied for {}", file.display()))?;
    let planned_mtime_ns = first.planned_mtime_ns;

    if edits
        .iter()
        .any(|edit| edit.planned_mtime_ns != planned_mtime_ns)
    {
        anyhow::bail!("inconsistent planned mtime metadata for {}", file.display());
    }

    Ok(planned_mtime_ns)
}

fn consistent_optional_sha256<'a, F>(
    file: &Path,
    label: &str,
    edits: &[&'a RewriteEdit],
    get: F,
) -> Result<Option<&'a str>>
where
    F: Fn(&'a RewriteEdit) -> Option<&'a str>,
{
    let mut expected: Option<&'a str> = None;
    let mut saw_none = false;
    for edit in edits {
        match get(edit) {
            Some(digest) => {
                if saw_none {
                    anyhow::bail!("inconsistent {label} metadata for {}", file.display());
                }
                match expected {
                    Some(first) if first != digest => {
                        anyhow::bail!("inconsistent {label} metadata for {}", file.display());
                    }
                    None => expected = Some(digest),
                    Some(_) => {}
                }
            }
            None => {
                if expected.is_some() {
                    anyhow::bail!("inconsistent {label} metadata for {}", file.display());
                }
                saw_none = true;
            }
        }
    }
    Ok(expected)
}

pub(super) fn planned_file_sha256_for_file<'a>(
    file: &Path,
    edits: &[&'a RewriteEdit],
) -> Result<Option<&'a str>> {
    consistent_optional_sha256(file, "planned file SHA-256", edits, |edit| {
        edit.planned_file_sha256.as_deref()
    })
}

pub(super) fn expected_file_sha256_for_file<'a>(
    file: &Path,
    edits: &[&'a RewriteEdit],
) -> Result<Option<&'a str>> {
    consistent_optional_sha256(file, "expected file SHA-256", edits, |edit| {
        edit.expected_file_sha256.as_deref()
    })
}

#[cfg(test)]
pub(super) fn file_mtime_ns(file: &Path) -> Result<u64> {
    let modified = std::fs::metadata(file)
        .with_context(|| format!("failed to read metadata for {}", file.display()))?
        .modified()
        .with_context(|| format!("failed to read modified time for {}", file.display()))?;
    system_time_to_unix_nanos(file, modified)
}

pub(super) fn system_time_to_unix_nanos(file: &Path, timestamp: SystemTime) -> Result<u64> {
    let duration = timestamp.duration_since(UNIX_EPOCH).with_context(|| {
        format!(
            "file modified time for {} predates the Unix epoch",
            file.display()
        )
    })?;

    u64::try_from(duration.as_nanos()).with_context(|| {
        format!(
            "file modified time for {} exceeds supported nanosecond range",
            file.display()
        )
    })
}

#[cfg(test)]
pub(super) fn atomic_write_file(file: &Path, contents: &[u8]) -> Result<()> {
    atomic_write_file_with_hook(file, contents, |_| Ok(()))
}

/// Overwrite a file directly for the one-shot plan+apply fast path.
#[cfg(test)]
pub(super) fn direct_write_file(file: &Path, contents: &[u8]) -> Result<()> {
    // The one-shot plan_and_apply path prioritizes sg-parity throughput over the temp-file rename
    // contract used by explicit plan+apply. We still reject stale files before writing, but once a
    // file has been planned from its current on-disk contents we overwrite it directly so Windows
    // rewrite apply is dominated by actual rewrite work instead of temp-file creation + rename.
    // On NTFS, in-place overwrites are journaled at the filesystem level, so after a crash readers
    // observe either the previous committed bytes or the completed overwrite rather than a half-
    // renamed temp file sequence. That trade-off matches sg's std::fs::write() behavior.
    //
    // That trade-off is about ATOMICITY (no temp-file + rename), and it is deliberate. It is NOT
    // a decision to follow symlinks: a bare `std::fs::write` here wrote THROUGH a git-tracked
    // symlink to its target, so `--apply` could overwrite a file outside the repo. Matching sg's
    // atomicity choice does not require inheriting that. The guard costs one open() flag and
    // leaves the direct-overwrite fast path intact.
    crate::safe_write::AnchoredTarget::open(file)?
        .write_direct(contents)
        .with_context(|| format!("failed to overwrite {}", file.display()))
}

#[cfg(test)]
pub(super) fn atomic_write_file_with_hook<F>(
    file: &Path,
    contents: &[u8],
    before_rename: F,
) -> Result<()>
where
    F: FnOnce(&Path) -> Result<()>,
{
    crate::safe_write::AnchoredTarget::open(file)?.write_atomic_with_hook(contents, before_rename)
}

pub(super) fn assign_edit_ids(edits: &mut [RewriteEdit]) {
    for (i, edit) in edits.iter_mut().enumerate() {
        let stem = edit
            .file
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("unknown");
        edit.id = format!(
            "e{i:04}:{stem}:{}-{}",
            edit.byte_range.start, edit.byte_range.end
        );
    }
}

pub(super) fn sort_rewrite_edits(edits: &mut [RewriteEdit]) {
    if edits.len() >= PAR_SORT_EDIT_THRESHOLD {
        edits.par_sort_by(|a, b| {
            a.file
                .cmp(&b.file)
                .then(a.byte_range.start.cmp(&b.byte_range.start))
        });
    } else {
        edits.sort_by(|a, b| {
            a.file
                .cmp(&b.file)
                .then(a.byte_range.start.cmp(&b.byte_range.start))
        });
    }
}

pub(super) fn canonical_language_key(lang: SupportLang) -> &'static str {
    match lang {
        SupportLang::Python => "python",
        SupportLang::JavaScript => "javascript",
        SupportLang::TypeScript => "typescript",
        SupportLang::Tsx => "tsx",
        SupportLang::Rust => "rust",
        _ => "unknown",
    }
}

pub(super) fn compile_batch_rewrites_by_lang(
    rewrites: &[BatchRewriteRule],
) -> Result<BTreeMap<String, Vec<CompiledBatchRewrite>>> {
    let mut compiled_by_lang: BTreeMap<String, Vec<CompiledBatchRewrite>> = BTreeMap::new();
    for rewrite in rewrites {
        let language = resolve_language(&rewrite.lang)?;
        let (compiled_pattern, tsx_pattern, tsx_only) = compile_rewrite_pattern_with_tsx_fallback(
            &rewrite.pattern,
            &rewrite.replacement,
            language,
        )?;
        compiled_by_lang
            .entry(canonical_language_key(language).to_string())
            .or_default()
            .push(CompiledBatchRewrite {
                replacement: rewrite.replacement.clone(),
                pattern: compiled_pattern,
                tsx_pattern,
                tsx_only,
            });
    }

    Ok(compiled_by_lang)
}

/// `written_so_far`: files an EARLIER language group already wrote (J-04), named on failure.
pub(super) fn collect_per_file_rewrite_outcomes(
    files: &[PathBuf],
    file_results: Vec<Result<Option<PerFileRewriteOutcome>>>,
    written_so_far: &mut Vec<PathBuf>,
) -> Result<(Vec<RewriteEdit>, Vec<OverlapRejection>)> {
    let wrote = |o: &Option<PerFileRewriteOutcome>| o.as_ref().is_some_and(|o| !o.edits.is_empty());
    let group = collect_group_results(files, file_results, written_so_far, wrote)?;
    let (mut edits, mut rejected_overlaps) = (Vec::new(), Vec::new());
    for outcome in group.into_iter().flatten() {
        edits.extend(outcome.edits);
        rejected_overlaps.extend(outcome.rejected_overlaps);
    }

    Ok((edits, rejected_overlaps))
}

pub(super) fn sort_overlap_rejections(rejections: &mut [OverlapRejection]) {
    rejections.sort_by(|left, right| {
        left.file
            .cmp(&right.file)
            .then(left.edit_a.start.cmp(&right.edit_a.start))
            .then(left.edit_b.start.cmp(&right.edit_b.start))
    });
}

pub(super) fn group_edits_by_file(edits: &[RewriteEdit]) -> Vec<(&Path, Vec<&RewriteEdit>)> {
    let mut edits_by_file: HashMap<&Path, Vec<&RewriteEdit>> = HashMap::new();
    for edit in edits {
        edits_by_file
            .entry(edit.file.as_path())
            .or_default()
            .push(edit);
    }

    let mut files: Vec<(&Path, Vec<&RewriteEdit>)> = edits_by_file.into_iter().collect();
    files.sort_by_key(|(left, _)| *left);
    for (_, file_edits) in &mut files {
        file_edits.sort_by_key(|left| left.byte_range.start);
    }
    files
}

pub(super) fn apply_edits_to_file_with_reader<R, W>(
    file: &Path,
    edits: &[&RewriteEdit],
    original_source: Option<&str>,
    read_source: &R,
    write_file: &W,
) -> Result<()>
where
    R: Fn(&Path) -> Result<String> + Sync,
    W: Fn(&Path, &[u8]) -> Result<()> + Sync,
{
    let loaded_source;
    let original = match original_source {
        Some(original_source) => original_source,
        None => {
            loaded_source = read_source(file)?;
            &loaded_source
        }
    };

    let rewritten = rewrite_source_with_edits(file, original, edits)?;
    write_file(file, rewritten.as_bytes())
}

pub(super) fn validate_no_overlaps(
    edits: Vec<RewriteEdit>,
) -> (Vec<RewriteEdit>, Vec<OverlapRejection>) {
    let mut valid = Vec::new();
    let mut rejected = Vec::new();

    let mut prev_range_by_file: HashMap<PathBuf, Range<usize>> = HashMap::new();

    for edit in edits {
        if let Some(prev_range) = prev_range_by_file.get(&edit.file) {
            if edit.byte_range.start < prev_range.end {
                rejected.push(OverlapRejection {
                    file: edit.file.clone(),
                    edit_a: prev_range.clone(),
                    edit_b: edit.byte_range.clone(),
                    reason: format!(
                        "edit at byte {} overlaps with previous edit ending at byte {}",
                        edit.byte_range.start, prev_range.end
                    ),
                });
                continue;
            }
        }
        prev_range_by_file.insert(edit.file.clone(), edit.byte_range.clone());
        valid.push(edit);
    }

    (valid, rejected)
}

pub(super) fn validate_batch_no_overlaps(
    edits: Vec<RewriteEdit>,
) -> (Vec<RewriteEdit>, Vec<OverlapRejection>) {
    let mut edits_by_file: BTreeMap<PathBuf, Vec<RewriteEdit>> = BTreeMap::new();
    for edit in edits {
        edits_by_file
            .entry(edit.file.clone())
            .or_default()
            .push(edit);
    }

    let mut valid = Vec::new();
    let mut rejected = Vec::new();

    for (file, file_edits) in edits_by_file {
        let mut file_rejections = Vec::new();

        for pair in file_edits.windows(2) {
            let edit_a = &pair[0];
            let edit_b = &pair[1];
            if edit_b.byte_range.start < edit_a.byte_range.end {
                file_rejections.push(OverlapRejection {
                    file: file.clone(),
                    edit_a: edit_a.byte_range.clone(),
                    edit_b: edit_b.byte_range.clone(),
                    reason: format!(
                        "batch rewrite overlap prevents applying edits to {}",
                        file.display()
                    ),
                });
            }
        }

        if file_rejections.is_empty() {
            valid.extend(file_edits);
        } else {
            rejected.extend(file_rejections);
        }
    }

    (valid, rejected)
}

#[cfg(test)]
mod c15_tests {
    use super::*;
    use std::fs;
    use tempfile::tempdir;

    #[test]
    fn f01_batch_rewrite_merges_language_aliases_into_single_group() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("app.py");
        fs::write(&file, "alpha()\nbeta()\n").unwrap();

        let rules = vec![
            BatchRewriteRule {
                pattern: "alpha()".to_string(),
                replacement: "ALPHA()".to_string(),
                lang: "py".to_string(),
            },
            BatchRewriteRule {
                pattern: "beta()".to_string(),
                replacement: "BETA()".to_string(),
                lang: "python".to_string(),
            },
        ];

        let backend = AstBackend::new();
        let planned = backend
            .plan_batch_rewrites(&rules, dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(planned.total_files_scanned, 1);
        assert_eq!(planned.total_edits, 2);

        let applied = backend
            .plan_and_apply_batch(&rules, dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(applied.total_files_scanned, 1);
        assert_eq!(applied.total_edits, 2);
        assert_eq!(fs::read_to_string(&file).unwrap(), "ALPHA()\nBETA()\n");
    }

    #[test]
    fn f05_resolve_language_and_file_match_support_tsx() {
        let lang = resolve_language("tsx").unwrap();
        assert_eq!(lang, SupportLang::Tsx);
        assert!(file_matches_language(Path::new("component.tsx"), lang));
        assert!(!file_matches_language(Path::new("module.ts"), lang));
        assert_eq!(canonical_language_key(lang), "tsx");
    }

    #[test]
    fn f06_jsx_pattern_under_typescript_scopes_to_tsx_files_only() {
        let dir = tempdir().unwrap();
        let tsx = dir.path().join("view.tsx");
        let ts = dir.path().join("logic.ts");
        fs::write(&tsx, "export const V = () => <div>{hello}</div>;\n").unwrap();
        fs::write(&ts, "export const x = 1 < 2;\n").unwrap();

        let backend = AstBackend::new();
        let matches = backend
            .search("<div>$X</div>", "typescript", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].file, tsx);

        let cli_matches = backend
            .search_for_cli("<div>$X</div>", "typescript", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(cli_matches.len(), 1);
        assert_eq!(cli_matches[0].file, tsx);

        let plan = backend
            .plan_and_apply(
                "<div>$X</div>",
                "<span>$X</span>",
                "typescript",
                dir.path().to_str().unwrap(),
            )
            .unwrap();
        assert_eq!(plan.total_edits, 1);
        assert_eq!(
            fs::read_to_string(&tsx).unwrap(),
            "export const V = () => <span>{hello}</span>;\n"
        );
        assert_eq!(
            fs::read_to_string(&ts).unwrap(),
            "export const x = 1 < 2;\n"
        );
    }

    #[test]
    fn f08_rust_fn_signature_fallback_dedupes_by_byte_range() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("lib.rs");
        fs::write(&file, "mod a { fn f() {} } mod b { fn f() {} }\n").unwrap();

        let backend = AstBackend::new();
        let cli_matches = backend
            .search_for_cli("fn f()", "rust", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(cli_matches.len(), 1);
        assert_eq!(cli_matches[0].matches.len(), 2);
        assert_ne!(
            cli_matches[0].matches[0].start_byte,
            cli_matches[0].matches[1].start_byte
        );
    }

    #[test]
    fn plan_and_apply_batch_merges_overlapping_tsx_and_typescript_rules() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("view.tsx");
        fs::write(
            &file,
            "const value = oldCall(1);\nexport const V = () => <div>{value}</div>;\n",
        )
        .unwrap();

        let rules = vec![
            BatchRewriteRule {
                pattern: "<div>$X</div>".to_string(),
                replacement: "<span>$X</span>".to_string(),
                lang: "tsx".to_string(),
            },
            BatchRewriteRule {
                pattern: "oldCall($A)".to_string(),
                replacement: "newCall($A)".to_string(),
                lang: "typescript".to_string(),
            },
        ];

        let backend = AstBackend::new();
        let planned = backend
            .plan_batch_rewrites(&rules, dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(planned.total_files_scanned, 1);
        assert_eq!(planned.total_edits, 2);
        assert!(planned.rejected_overlaps.is_empty());
        let applied = backend
            .plan_and_apply_batch(&rules, dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(applied.total_files_scanned, 1);
        assert_eq!(applied.total_edits, 2);
        assert!(applied.rejected_overlaps.is_empty());
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "const value = newCall(1);\nexport const V = () => <span>{value}</span>;\n"
        );
    }

    #[test]
    fn c16_f08_merge_prepared_rewrite_file_checks_snapshot_consistency() {
        let file = PathBuf::from("component.tsx");
        let make_edit = |id: &str| RewriteEdit {
            id: id.to_string(),
            file: file.clone(),
            planned_mtime_ns: 100,
            planned_file_sha256: Some("sha-a".to_string()),
            expected_file_sha256: None,
            line: 1,
            byte_range: 0..3,
            original_text: "foo".to_string(),
            replacement_text: "bar".to_string(),
            metavar_env: HashMap::new(),
        };
        let make_prepared = |sha: &str, mtime: u64, id: &str| PreparedRewriteFile {
            file: file.clone(),
            original_source: "foo".to_string(),
            original_sha256: sha.to_string(),
            original_mtime_ns: mtime,
            edits: vec![make_edit(id)],
        };

        let mut merged = BTreeMap::new();
        merge_prepared_rewrite_file(&mut merged, make_prepared("sha-a", 100, "e1")).unwrap();
        merge_prepared_rewrite_file(&mut merged, make_prepared("sha-a", 100, "e2")).unwrap();
        assert_eq!(merged[&file].edits.len(), 2);

        let sha_err = merge_prepared_rewrite_file(&mut merged, make_prepared("sha-b", 100, "e3"))
            .unwrap_err();
        assert!(sha_err
            .to_string()
            .contains("stale file modified between batch rewrite groups"));

        let mtime_err = merge_prepared_rewrite_file(&mut merged, make_prepared("sha-a", 200, "e4"))
            .unwrap_err();
        assert!(mtime_err
            .to_string()
            .contains("stale file modified between batch rewrite groups"));
    }
}

#[cfg(test)]
mod c20_d3_tests {
    use super::*;

    const PY_IF: &str = "if $A:\n    $B";
    const JS_IF: &str = "if ($A) { $$$B return $R }";

    /// (helper span, upstream span) of every match.
    fn spans(
        lang: SupportLang,
        pattern: &Pattern,
        source: &str,
    ) -> Vec<(Range<usize>, Option<usize>)> {
        let ast = lang.ast_grep(source);
        ast.root()
            .find_all(pattern.clone())
            .map(|matched| {
                let span = matched_span(Path::new("t"), pattern, &matched).unwrap();
                let upstream = pattern.get_match_len(matched.get_node().clone());
                (span, upstream)
            })
            .collect()
    }

    #[test]
    fn matched_span_agrees_with_upstream_match_len() {
        use SupportLang::{JavaScript as Js, Python as Py, Rust as Rs};
        let rows = [
            (Py, PY_IF, "if x:\n    go()\nelse:\n    keep()\n"),
            (
                Py,
                PY_IF,
                "if x:\n    if y:\n        b()\n    else:\n        c()\nelse:\n    d()\n",
            ),
            (Py, "def h():\n    $$$B", "def h():\n    a()\n    b()\n"),
            (Js, "const $A = foo()", "const x = foo();\n"),
            (Js, JS_IF, "if (x) { go(); return 1 } else { keep() }"),
            (Js, "foo($$$ARGS)", "foo();"),
            (Js, "foo($$$ARGS)", "foo(a);"),
            (Js, "foo($$$ARGS)", "foo(a, b);"),
            (Js, "return $A", "function f() { return 1; }"),
            (Js, "$A", "foo(a);"),
            (
                Js,
                "if ($A) { $$$B }",
                "if (a) { x() } else if (b) { y() } else { z() }",
            ),
            (Rs, "let $A = $B;", "fn f() { let x = 1; let y = g(x); }"),
            (
                Rs,
                "match $A { $$$ARMS }",
                "fn f(v: u8) { match v { 0 => a(), _ => b() } }",
            ),
        ];
        let contextual = "static create($$$A) { $$$B }";
        let contextual = (
            Js,
            build_js_ts_method_contextual_pattern(contextual, Js).unwrap(),
            "class K { static create(a) { return a; } }",
        );
        let rows = rows
            .into_iter()
            .map(|(lang, pattern, source)| (lang, Pattern::new(pattern, lang), source))
            .chain([contextual]);
        for (lang, pattern, source) in rows {
            let found = spans(lang, &pattern, source);
            assert!(!found.is_empty(), "no match in {source:?}");
            for (span, upstream) in found {
                let len = upstream.unwrap_or_else(|| panic!("upstream None for {source:?}"));
                assert_eq!(span, span.start..span.start + len, "{source:?}");
            }
        }
    }

    // Red here means an ast-grep-core upgrade fixed upstream: delete `matched_span`.
    #[test]
    fn matched_span_differs_from_upstream_only_on_known_upstream_defects() {
        use SupportLang::{JavaScript as Js, Python as Py};
        let rows = [
            (
                Py,
                "if $A:\n    $$$B\n    return $R",
                "if x:\n    return 1\nelse:\n    keep()\n",
                "if x:\n    return 1",
            ),
            (
                Js,
                JS_IF,
                "if (x) { return 1 } else { keep() }",
                "if (x) { return 1 }",
            ),
            (Js, "setup($$$P, $L)", "setup(cb);", "setup(cb)"),
            (
                Py,
                "if c:\n    $A\n    $$$B\n    f($A)",
                "if c:\n    x\n    y\n    f(q)\n    f(x)\n",
                "if c:\n    x\n    y\n    f(q)\n    f(x)",
            ),
            (
                Py,
                "def h():\n    $$$E\n    g($$$P, last)",
                "def h():\n    g(last)\n    g(x, last)\n",
                "def h():\n    g(last)",
            ),
            (
                Py,
                "def h():\n    $$$PRE\n    if a:\n        done()",
                "def h():\n    if a:\n        done()\n    if a:\n        done()\n        extra()\n",
                "def h():\n    if a:\n        done()",
            ),
        ];
        for (lang, pattern, source, expected) in rows {
            let found = spans(lang, &Pattern::new(pattern, lang), source);
            let (span, upstream) = found.first().unwrap();
            assert_eq!(&source[span.clone()], expected);
            assert_ne!(*upstream, Some(span.len()), "{source:?}");
        }
    }

    #[test]
    fn matched_span_refuses_non_smart_strictness() {
        let lang = SupportLang::JavaScript;
        let pattern = Pattern::new("foo($A)", lang).with_strictness(MatchStrictness::Ast);
        let ast = lang.ast_grep("foo(a);");
        let matched = ast.root().find(pattern.clone()).unwrap();

        let error = matched_span(Path::new("t"), &pattern, &matched).unwrap_err();

        assert!(error.to_string().contains("smart strictness"), "{error}");
    }
}
