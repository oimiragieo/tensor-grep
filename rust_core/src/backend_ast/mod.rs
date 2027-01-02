use crate::apply_report::{collect_group_results, partition_apply_results};
use anyhow::{Context, Result};
use ast_grep_core::{
    matcher::NodeMatch, meta_var::MetaVariable, tree_sitter::LanguageExt, Node, Pattern,
};
use ast_grep_language::SupportLang;
use ignore::{
    types::{Types, TypesBuilder},
    WalkBuilder,
};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap};
use std::convert::TryFrom;
use std::ops::Range;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

mod anchored_apply;

const UTF8_BOM: &[u8; 3] = b"\xEF\xBB\xBF";
const BINARY_SCAN_BYTES: usize = 8192;
/// Maximum source-file size read by native rewrite planning and apply paths.
pub const MAX_REWRITE_FILE_BYTES: u64 = 100 * 1024 * 1024;
const PAR_SORT_EDIT_THRESHOLD: usize = 512;

struct RewriteSource {
    bom_len: usize,
    original_source: String,
    planned_mtime_ns: u64,
    planned_file_sha256: String,
}

impl RewriteSource {
    fn ast_source(&self) -> &str {
        &self.original_source[self.bom_len..]
    }
}

struct PreparedRewriteFile {
    file: PathBuf,
    original_source: String,
    original_sha256: String,
    original_mtime_ns: u64,
    edits: Vec<RewriteEdit>,
}

fn merge_prepared_rewrite_file(
    merged_by_file: &mut BTreeMap<PathBuf, PreparedRewriteFile>,
    prepared: PreparedRewriteFile,
) -> Result<()> {
    match merged_by_file.get_mut(&prepared.file) {
        Some(existing) => {
            if existing.original_sha256 != prepared.original_sha256
                || existing.original_mtime_ns != prepared.original_mtime_ns
            {
                anyhow::bail!(
                    "stale file modified between batch rewrite groups: {}",
                    prepared.file.display()
                );
            }
            existing.edits.extend(prepared.edits);
        }
        None => {
            merged_by_file.insert(prepared.file.clone(), prepared);
        }
    }
    Ok(())
}

struct PreparedApplyFile {
    file: PathBuf,
    original_source: String,
    original_sha256: String,
    original_mtime_ns: u64,
    valid_edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
}

struct PerFileRewriteOutcome {
    edits: Vec<RewriteEdit>,
    rejected_overlaps: Vec<OverlapRejection>,
}

#[derive(Clone, Copy)]
enum ApplyExecution {
    Parallel,
    #[cfg(test)]
    Sequential,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EditCandidate {
    pub file: PathBuf,
    pub byte_range: Range<usize>,
    pub metavar_env: HashMap<String, String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AstMetaVariableCapture {
    pub text: String,
    pub byte_range: Range<usize>,
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct AstMetaVariables {
    pub single: BTreeMap<String, AstMetaVariableCapture>,
    pub multi: BTreeMap<String, Vec<AstMetaVariableCapture>>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AstMatch {
    pub file: PathBuf,
    pub line: usize,
    pub matched_text: String,
    pub candidate: EditCandidate,
    pub meta_variables: AstMetaVariables,
}

impl AstMatch {
    pub fn format_for_cli(&self) -> String {
        format!(
            "{}:{}:{}",
            self.file.display(),
            self.line,
            self.matched_text
        )
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AstCliMatch {
    pub line: usize,
    /// Byte offset of the matched AST node's start (M16 F1: the union
    /// dedupe identity for composite rules is the SPAN, so two distinct nodes
    /// on the same line each count).
    pub start_byte: usize,
    /// Byte offset one past the matched AST node's end (see `start_byte`).
    pub end_byte: usize,
    pub matched_text: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AstCliFileMatches {
    pub file: PathBuf,
    pub matches: Vec<AstCliMatch>,
}

#[derive(Clone)]
struct CompiledAstPattern {
    pattern: Pattern,
    tsx_pattern: Option<Pattern>,
    tsx_only: bool,
    rust_function_signature_fallback: Option<RustFunctionSignatureFallback>,
}

#[derive(Clone)]
struct RustFunctionSignatureFallback {
    visibility: Option<String>,
    name_pattern: Pattern,
    parameters_pattern: Option<Pattern>,
    raw_params: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RewriteEdit {
    pub id: String,
    pub file: PathBuf,
    pub planned_mtime_ns: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub planned_file_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_file_sha256: Option<String>,
    pub line: usize,
    pub byte_range: Range<usize>,
    pub original_text: String,
    pub replacement_text: String,
    pub metavar_env: HashMap<String, String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RewritePlan {
    pub version: u32,
    pub routing_backend: &'static str,
    pub routing_reason: &'static str,
    pub sidecar_used: bool,
    pub pattern: String,
    pub replacement: String,
    pub lang: String,
    pub total_files_scanned: usize,
    pub total_edits: usize,
    pub edits: Vec<RewriteEdit>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub rejected_overlaps: Vec<OverlapRejection>,
    #[serde(flatten)]
    pub unparsed: Option<UnparsedFiles>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BatchRewriteRule {
    pub pattern: String,
    pub replacement: String,
    pub lang: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct BatchRewritePlan {
    pub version: u32,
    pub routing_backend: &'static str,
    pub routing_reason: &'static str,
    pub sidecar_used: bool,
    pub rewrites: Vec<BatchRewriteRule>,
    pub total_files_scanned: usize,
    pub total_edits: usize,
    pub edits: Vec<RewriteEdit>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub rejected_overlaps: Vec<OverlapRejection>,
    #[serde(flatten)]
    pub unparsed: Option<UnparsedFiles>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OverlapRejection {
    pub file: PathBuf,
    pub edit_a: Range<usize>,
    pub edit_b: Range<usize>,
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct VerifyResult {
    pub total_edits: usize,
    pub verified: usize,
    pub mismatches: Vec<VerifyMismatch>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct VerifyMismatch {
    pub edit_id: String,
    pub file: PathBuf,
    pub line: usize,
    pub expected: String,
    pub actual: String,
}

impl RewritePlan {
    pub fn verify(&self, _backend: &AstBackend) -> Result<VerifyResult> {
        verify_rewrite_edits(&self.edits)
    }

    pub fn generate_diff(&self) -> Result<String> {
        generate_diff_for_edits(&self.edits)
    }
}

impl BatchRewritePlan {
    pub fn verify(&self, _backend: &AstBackend) -> Result<VerifyResult> {
        verify_rewrite_edits(&self.edits)
    }

    pub fn generate_diff(&self) -> Result<String> {
        generate_diff_for_edits(&self.edits)
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct DiffLine<'a> {
    text: &'a str,
    has_newline: bool,
}

fn split_diff_lines(source: &str) -> Vec<DiffLine<'_>> {
    source
        .split_inclusive('\n')
        .map(|piece| {
            if let Some(without_lf) = piece.strip_suffix('\n') {
                DiffLine {
                    text: without_lf,
                    has_newline: true,
                }
            } else {
                DiffLine {
                    text: piece,
                    has_newline: false,
                }
            }
        })
        .collect()
}

fn push_diff_line(out: &mut String, prefix: char, line: DiffLine<'_>) {
    out.push(prefix);
    out.push_str(line.text);
    out.push('\n');
    if !line.has_newline {
        out.push_str("\\ No newline at end of file\n");
    }
}

fn emit_unified_hunks(
    old: &[DiffLine<'_>],
    new: &[DiffLine<'_>],
    context: usize,
    out: &mut String,
) {
    let mut i = 0;
    let mut j = 0;

    while i < old.len() || j < new.len() {
        if i < old.len() && j < new.len() && old[i] == new[j] {
            i += 1;
            j += 1;
            continue;
        }

        let hunk_start_i = i.saturating_sub(context);
        let hunk_start_j = j.saturating_sub(context);

        let mut hunk_old: Vec<(char, DiffLine<'_>)> = Vec::new();
        let mut hunk_new: Vec<(char, DiffLine<'_>)> = Vec::new();

        for line in &old[hunk_start_i..i] {
            hunk_old.push((' ', *line));
        }
        for line in &new[hunk_start_j..j] {
            hunk_new.push((' ', *line));
        }

        while i < old.len() || j < new.len() {
            if i < old.len() && j < new.len() && old[i] == new[j] {
                let mut trailing = 0;
                let mut ti = i;
                let mut tj = j;
                while ti < old.len() && tj < new.len() && old[ti] == new[tj] {
                    trailing += 1;
                    ti += 1;
                    tj += 1;
                }
                if trailing > context * 2 || (ti >= old.len() && tj >= new.len()) {
                    let take = trailing.min(context);
                    for k in 0..take {
                        hunk_old.push((' ', old[i + k]));
                        hunk_new.push((' ', new[j + k]));
                    }
                    i += trailing;
                    j += trailing;
                    break;
                }
                for k in 0..trailing {
                    hunk_old.push((' ', old[i + k]));
                    hunk_new.push((' ', new[j + k]));
                }
                i += trailing;
                j += trailing;
            } else {
                if i < old.len() && (j >= new.len() || Some(&old[i]) != new.get(j)) {
                    hunk_old.push(('-', old[i]));
                    i += 1;
                }
                if j < new.len() && (i >= old.len() || Some(&new[j]) != old.get(i)) {
                    hunk_new.push(('+', new[j]));
                    j += 1;
                }
            }
        }

        let old_count = hunk_old.len();
        let new_count = hunk_new.len();
        let old_start = if old_count == 0 {
            hunk_start_i
        } else {
            hunk_start_i + 1
        };
        let new_start = if new_count == 0 {
            hunk_start_j
        } else {
            hunk_start_j + 1
        };
        out.push_str(&format!(
            "@@ -{},{} +{},{} @@\n",
            old_start, old_count, new_start, new_count,
        ));

        let mut oi = 0;
        let mut ni = 0;
        while oi < hunk_old.len() || ni < hunk_new.len() {
            if oi < hunk_old.len()
                && hunk_old[oi].0 == ' '
                && ni < hunk_new.len()
                && hunk_new[ni].0 == ' '
                && hunk_old[oi].1 == hunk_new[ni].1
            {
                push_diff_line(out, ' ', hunk_old[oi].1);
                oi += 1;
                ni += 1;
            } else {
                while oi < hunk_old.len() && hunk_old[oi].0 == '-' {
                    push_diff_line(out, '-', hunk_old[oi].1);
                    oi += 1;
                }
                while ni < hunk_new.len() && hunk_new[ni].0 == '+' {
                    push_diff_line(out, '+', hunk_new[ni].1);
                    ni += 1;
                }
                if oi < hunk_old.len() && hunk_old[oi].0 == ' ' {
                    continue;
                }
                if ni < hunk_new.len() && hunk_new[ni].0 == ' ' {
                    continue;
                }
            }
        }
    }
}

#[cfg(test)]
thread_local! {
    static AFTER_REWRITE_PREFLIGHT_HOOK: std::cell::RefCell<Option<Box<dyn FnOnce()>>> =
        const { std::cell::RefCell::new(None) };
    static BEFORE_REWRITE_APPLY_HOOK: std::cell::RefCell<Option<Box<dyn FnOnce()>>> =
        const { std::cell::RefCell::new(None) };
}

#[cfg(test)]
fn set_after_rewrite_preflight_hook(hook: impl FnOnce() + 'static) {
    AFTER_REWRITE_PREFLIGHT_HOOK.with(|cell| {
        *cell.borrow_mut() = Some(Box::new(hook));
    });
}

#[cfg(test)]
fn invoke_after_rewrite_preflight_hook() {
    AFTER_REWRITE_PREFLIGHT_HOOK.with(|cell| {
        if let Some(hook) = cell.borrow_mut().take() {
            hook();
        }
    });
}

#[cfg(test)]
fn set_before_rewrite_apply_hook(hook: impl FnOnce() + 'static) {
    BEFORE_REWRITE_APPLY_HOOK.with(|cell| {
        *cell.borrow_mut() = Some(Box::new(hook));
    });
}

#[cfg(test)]
fn invoke_before_rewrite_apply_hook() {
    BEFORE_REWRITE_APPLY_HOOK.with(|cell| {
        if let Some(hook) = cell.borrow_mut().take() {
            hook();
        }
    });
}

fn prepare_apply_file(
    prepared: Option<PreparedRewriteFile>,
    batch_mode: bool,
) -> Result<Option<PreparedApplyFile>> {
    let Some(mut prepared) = prepared else {
        return Ok(None);
    };
    sort_rewrite_edits(&mut prepared.edits);
    let (valid_edits, rejected_overlaps) = if batch_mode {
        validate_batch_no_overlaps(prepared.edits)
    } else {
        validate_no_overlaps(prepared.edits)
    };
    let mut valid_edits = valid_edits;
    if !valid_edits.is_empty() {
        let file_edits: Vec<&RewriteEdit> = valid_edits.iter().collect();
        let rewritten =
            rewrite_source_with_edits(&prepared.file, &prepared.original_source, &file_edits)?;
        let expected_digest = sha256_hex(rewritten.as_bytes());
        for edit in &mut valid_edits {
            edit.expected_file_sha256 = Some(expected_digest.clone());
        }
    }
    Ok(Some(PreparedApplyFile {
        file: prepared.file,
        original_source: prepared.original_source,
        original_sha256: prepared.original_sha256,
        original_mtime_ns: prepared.original_mtime_ns,
        valid_edits,
        rejected_overlaps,
    }))
}

fn validate_prepared_rewrite_files(
    prepared_files: Vec<Option<PreparedApplyFile>>,
) -> Result<Vec<Option<anchored_apply::ValidatedPreparedRewriteFile>>> {
    let results: Vec<Result<Option<anchored_apply::ValidatedPreparedRewriteFile>>> = prepared_files
        .into_par_iter()
        .map(|item| match item {
            None => Ok(None),
            Some(item) => {
                // Refused here, before any file is written.
                if !item.valid_edits.is_empty() {
                    crate::safe_write::open_target_or_mcp_primary(&item.file)?
                        .require_single_link()?;
                }
                anchored_apply::validate_prepared_rewrite_file(
                    item.file,
                    item.original_source,
                    item.original_sha256,
                    item.original_mtime_ns,
                    item.valid_edits,
                    item.rejected_overlaps,
                )
            }
        })
        .collect();
    results.into_iter().collect()
}

fn write_prepared_rewrite_files(
    validated_files: Vec<Option<anchored_apply::ValidatedPreparedRewriteFile>>,
) -> Vec<Result<Option<PerFileRewriteOutcome>>> {
    validated_files
        .into_par_iter()
        .map(anchored_apply::write_prepared_rewrite_file)
        .collect()
}

pub struct AstBackend;

struct CompiledBatchRewrite {
    replacement: String,
    pattern: Pattern,
    tsx_pattern: Option<Pattern>,
    tsx_only: bool,
}

impl Default for AstBackend {
    fn default() -> Self {
        Self::new()
    }
}

impl AstBackend {
    pub fn new() -> Self {
        Self
    }

    pub fn search(&self, pattern: &str, lang: &str, path: &str) -> Result<Vec<AstMatch>> {
        self.search_with_prefilter(pattern, lang, path, true)
    }

    fn search_with_prefilter(
        &self,
        pattern: &str,
        lang: &str,
        path: &str,
        prefilter_enabled: bool,
    ) -> Result<Vec<AstMatch>> {
        Ok(self
            .search_with_prefilter_stats(pattern, lang, path, prefilter_enabled)?
            .matches)
    }

    pub fn search_with_stats(
        &self,
        pattern: &str,
        lang: &str,
        path: &str,
    ) -> Result<AstSearchStats<AstMatch>> {
        self.search_with_prefilter_stats(pattern, lang, path, true)
    }

    fn search_with_prefilter_stats(
        &self,
        pattern: &str,
        lang: &str,
        path: &str,
        prefilter_enabled: bool,
    ) -> Result<AstSearchStats<AstMatch>> {
        let language = resolve_language(lang)?;
        let compiled_pattern = compile_ast_pattern(pattern, language)?;
        search_path_with_prefilter_stats(
            &compiled_pattern,
            language,
            Path::new(path),
            prefilter_enabled,
        )
    }

    pub fn search_for_cli(
        &self,
        pattern: &str,
        lang: &str,
        path: &str,
    ) -> Result<Vec<AstCliFileMatches>> {
        Ok(self.search_for_cli_with_stats(pattern, lang, path)?.matches)
    }

    pub fn search_for_cli_with_stats(
        &self,
        pattern: &str,
        lang: &str,
        path: &str,
    ) -> Result<AstSearchStats<AstCliFileMatches>> {
        let language = resolve_language(lang)?;
        let compiled_pattern = compile_ast_pattern(pattern, language)?;
        search_path_for_cli_stats(&compiled_pattern, language, Path::new(path), true)
    }

    pub fn search_many_for_cli(
        &self,
        pattern: &str,
        lang: &str,
        files: &[PathBuf],
    ) -> Result<Vec<AstCliFileMatches>> {
        Ok(self
            .search_many_for_cli_with_stats(pattern, lang, files)?
            .matches)
    }

    pub fn search_many_for_cli_with_stats(
        &self,
        pattern: &str,
        lang: &str,
        files: &[PathBuf],
    ) -> Result<AstSearchStats<AstCliFileMatches>> {
        let language = resolve_language(lang)?;
        let compiled_pattern = compile_ast_pattern(pattern, language)?;

        let prefilter_literal = extract_prefilter_literal(&compiled_pattern.pattern);
        let query_bits = crate::structural_index::extract_pattern_query_bits(
            &compiled_pattern.pattern,
            language,
            compiled_pattern.rust_function_signature_fallback.is_some(),
        );
        let scope_dir = common_ancestor_dir(files);
        let (candidate_files, _stats) = crate::structural_index::filter_candidates_with_stats(
            &scope_dir, language, files, query_bits,
        );

        let per_file_matches: Result<Vec<(Vec<AstCliMatch>, Option<AstSkip>)>> = candidate_files
            .par_iter()
            .map(|file| {
                AstBackend::search_file_for_cli_static_with_status(
                    &compiled_pattern,
                    language,
                    prefilter_literal.as_deref(),
                    file,
                )
            })
            .collect();

        let mut stats = AstSearchStats::default();
        for (file, (matches, skip)) in candidate_files.into_iter().zip(per_file_matches?) {
            stats.record_skip(&file, skip);
            if !matches.is_empty() {
                stats.matches.push(AstCliFileMatches { file, matches });
            }
        }
        Ok(stats)
    }

    pub fn plan_rewrites(
        &self,
        pattern: &str,
        replacement: &str,
        lang: &str,
        path: &str,
    ) -> Result<RewritePlan> {
        let language = resolve_language(lang)?;
        let (compiled_pattern, tsx_pattern, tsx_only) =
            compile_rewrite_pattern_with_tsx_fallback(pattern, replacement, language)?;
        let (total_files_scanned, prepared_files, unparsed) =
            Self::collect_prepared_single_rewrite_files(
                &compiled_pattern,
                tsx_pattern.as_ref(),
                tsx_only,
                replacement,
                language,
                Path::new(path),
            )?;
        let mut merged_by_file: BTreeMap<PathBuf, PreparedRewriteFile> = BTreeMap::new();
        for prepared in prepared_files {
            merge_prepared_rewrite_file(&mut merged_by_file, prepared)?;
        }
        let mut edits = Vec::new();
        let mut original_sources = HashMap::with_capacity(merged_by_file.len());
        for (file, prepared) in merged_by_file {
            original_sources.insert(file, prepared.original_source);
            edits.extend(prepared.edits);
        }

        sort_rewrite_edits(&mut edits);
        assign_edit_ids(&mut edits);
        let (mut valid_edits, rejected_overlaps) = validate_no_overlaps(edits);
        populate_expected_file_sha256(&mut valid_edits, &original_sources)?;

        Ok(RewritePlan {
            version: 1,
            routing_backend: "AstBackend",
            routing_reason: "ast-native",
            sidecar_used: false,
            pattern: pattern.to_string(),
            replacement: replacement.to_string(),
            lang: lang.to_string(),
            total_files_scanned,
            total_edits: valid_edits.len(),
            edits: valid_edits,
            rejected_overlaps,
            unparsed: UnparsedFiles::from_paths(unparsed),
        })
    }

    pub fn plan_batch_rewrites(
        &self,
        rewrites: &[BatchRewriteRule],
        path: &str,
    ) -> Result<BatchRewritePlan> {
        if rewrites.is_empty() {
            anyhow::bail!("batch rewrite config requires at least one rewrite rule");
        }

        let compiled_by_lang = compile_batch_rewrites_by_lang(rewrites)?;
        let (total_files_scanned, prepared_files, unparsed) =
            Self::collect_prepared_batch_rewrite_files(Path::new(path), &compiled_by_lang)?;
        let mut merged_by_file: BTreeMap<PathBuf, PreparedRewriteFile> = BTreeMap::new();
        for prepared in prepared_files {
            merge_prepared_rewrite_file(&mut merged_by_file, prepared)?;
        }
        let mut edits = Vec::new();
        let mut original_sources = HashMap::with_capacity(merged_by_file.len());
        for (file, prepared) in merged_by_file {
            original_sources.insert(file, prepared.original_source);
            edits.extend(prepared.edits);
        }

        sort_rewrite_edits(&mut edits);
        assign_edit_ids(&mut edits);
        let (mut valid_edits, rejected_overlaps) = validate_batch_no_overlaps(edits);
        populate_expected_file_sha256(&mut valid_edits, &original_sources)?;

        Ok(BatchRewritePlan {
            version: 1,
            routing_backend: "AstBackend",
            routing_reason: "ast-native",
            sidecar_used: false,
            rewrites: rewrites.to_vec(),
            total_files_scanned,
            total_edits: valid_edits.len(),
            edits: valid_edits,
            rejected_overlaps,
            unparsed: UnparsedFiles::from_paths(unparsed),
        })
    }

    pub fn apply_rewrites(plan: &RewritePlan) -> Result<usize> {
        apply_edit_set(&plan.edits)
    }

    #[doc(hidden)]
    pub fn apply_rewrites_with_targets(
        plan: &RewritePlan,
        targets: &HashMap<PathBuf, std::sync::Arc<crate::safe_write::AnchoredTarget>>,
    ) -> Result<usize> {
        anchored_apply::apply_edit_set_with_targets(&plan.edits, targets)
    }

    pub fn apply_batch_rewrites(plan: &BatchRewritePlan) -> Result<usize> {
        apply_edit_set(&plan.edits)
    }

    #[doc(hidden)]
    pub fn apply_batch_rewrites_with_targets(
        plan: &BatchRewritePlan,
        targets: &HashMap<PathBuf, std::sync::Arc<crate::safe_write::AnchoredTarget>>,
    ) -> Result<usize> {
        anchored_apply::apply_edit_set_with_targets(&plan.edits, targets)
    }

    pub fn plan_and_apply(
        &self,
        pattern: &str,
        replacement: &str,
        lang: &str,
        path: &str,
    ) -> Result<RewritePlan> {
        let language = resolve_language(lang)?;
        let (compiled_pattern, tsx_pattern, tsx_only) =
            compile_rewrite_pattern_with_tsx_fallback(pattern, replacement, language)?;
        let files = collect_source_files(Path::new(path), language)?;
        ensure_rewrite_files_within_size_limit(&files)?;
        #[cfg(test)]
        invoke_after_rewrite_preflight_hook();
        let total_files_scanned = files.len();
        let planned_results: Vec<Result<Option<PreparedApplyFile>>> = files
            .par_iter()
            .map(|file| {
                let prepared = Self::plan_file_rewrites_prepared(
                    &compiled_pattern,
                    tsx_pattern.as_ref(),
                    tsx_only,
                    replacement,
                    language,
                    file,
                )?;
                prepare_apply_file(prepared, false)
            })
            .collect();
        let mut unparsed = Vec::new();
        let planned = UnparsedFiles::split(planned_results, &mut unparsed)?;
        UnparsedFiles::refuse_apply(&UnparsedFiles::from_paths(unparsed))?;
        // One entry per result below: files without a match are no longer among them.
        let planned_files: Vec<PathBuf> = planned.iter().map(|item| item.file.clone()).collect();
        let prepared_files = planned.into_iter().map(Some).collect();

        #[cfg(test)]
        invoke_before_rewrite_apply_hook();
        let validated_files = validate_prepared_rewrite_files(prepared_files)?;
        let file_results = write_prepared_rewrite_files(validated_files);
        let (mut valid_edits, mut rejected_overlaps) =
            collect_per_file_rewrite_outcomes(&planned_files, file_results, &mut Vec::new())?;
        sort_rewrite_edits(&mut valid_edits);
        sort_overlap_rejections(&mut rejected_overlaps);
        assign_edit_ids(&mut valid_edits);

        Ok(RewritePlan {
            version: 1,
            routing_backend: "AstBackend",
            routing_reason: "ast-native",
            sidecar_used: false,
            pattern: pattern.to_string(),
            replacement: replacement.to_string(),
            lang: lang.to_string(),
            total_files_scanned,
            total_edits: valid_edits.len(),
            edits: valid_edits,
            rejected_overlaps,
            unparsed: None,
        })
    }

    pub fn plan_and_apply_batch(
        &self,
        rewrites: &[BatchRewriteRule],
        path: &str,
    ) -> Result<BatchRewritePlan> {
        if rewrites.is_empty() {
            anyhow::bail!("batch rewrite config requires at least one rewrite rule");
        }

        let compiled_by_lang = compile_batch_rewrites_by_lang(rewrites)?;
        let mut seen_files = std::collections::BTreeSet::new();
        let mut batch_groups = Vec::with_capacity(compiled_by_lang.len());
        for (lang_name, rules) in &compiled_by_lang {
            let language = resolve_language(lang_name)?;
            let files = collect_batch_source_files(Path::new(path), language)?;
            ensure_rewrite_files_within_size_limit(&files)?;
            seen_files.extend(files.iter().cloned());
            batch_groups.push((language, rules, files));
        }
        let total_files_scanned = seen_files.len();
        #[cfg(test)]
        invoke_after_rewrite_preflight_hook();

        let mut merged_by_file: BTreeMap<PathBuf, PreparedRewriteFile> = BTreeMap::new();
        let mut unparsed = Vec::new();
        for (language, rules, files) in batch_groups {
            let planned_results: Vec<Result<Option<PreparedRewriteFile>>> = files
                .par_iter()
                .map(|file| Self::plan_file_batch_rewrites_prepared(rules, language, file))
                .collect();
            for prepared in UnparsedFiles::split(planned_results, &mut unparsed)? {
                merge_prepared_rewrite_file(&mut merged_by_file, prepared)?;
            }
        }
        UnparsedFiles::refuse_apply(&UnparsedFiles::from_paths(unparsed))?;

        let merged_files: Vec<PathBuf> = merged_by_file.keys().cloned().collect();
        let prepared_results: Vec<Result<Option<PreparedApplyFile>>> = merged_by_file
            .into_values()
            .collect::<Vec<_>>()
            .into_par_iter()
            .map(|prepared| prepare_apply_file(Some(prepared), true))
            .collect();
        let prepared_files: Vec<Option<PreparedApplyFile>> =
            prepared_results.into_iter().collect::<Result<Vec<_>>>()?;

        #[cfg(test)]
        invoke_before_rewrite_apply_hook();
        let validated_files = validate_prepared_rewrite_files(prepared_files)?;
        let file_results = write_prepared_rewrite_files(validated_files);
        let (mut valid_edits, mut rejected_overlaps) =
            collect_per_file_rewrite_outcomes(&merged_files, file_results, &mut Vec::new())?;

        sort_rewrite_edits(&mut valid_edits);
        sort_overlap_rejections(&mut rejected_overlaps);
        assign_edit_ids(&mut valid_edits);

        Ok(BatchRewritePlan {
            version: 1,
            routing_backend: "AstBackend",
            routing_reason: "ast-native",
            sidecar_used: false,
            rewrites: rewrites.to_vec(),
            total_files_scanned,
            total_edits: valid_edits.len(),
            edits: valid_edits,
            rejected_overlaps,
            unparsed: None,
        })
    }

    fn collect_prepared_single_rewrite_files(
        pattern: &Pattern,
        tsx_pattern: Option<&Pattern>,
        tsx_only: bool,
        replacement: &str,
        lang: SupportLang,
        path: &Path,
    ) -> Result<(usize, Vec<PreparedRewriteFile>, Vec<PathBuf>)> {
        let files = collect_source_files(path, lang)?;
        let total_files_scanned = files.len();

        let file_results: Vec<Result<Option<PreparedRewriteFile>>> = files
            .par_iter()
            .map(|file| {
                Self::plan_file_rewrites_prepared(
                    pattern,
                    tsx_pattern,
                    tsx_only,
                    replacement,
                    lang,
                    file,
                )
            })
            .collect();

        let mut unparsed = Vec::new();
        let prepared_files = UnparsedFiles::split(file_results, &mut unparsed)?;

        Ok((total_files_scanned, prepared_files, unparsed))
    }

    fn collect_prepared_batch_rewrite_files(
        search_root: &Path,
        compiled_by_lang: &BTreeMap<String, Vec<CompiledBatchRewrite>>,
    ) -> Result<(usize, Vec<PreparedRewriteFile>, Vec<PathBuf>)> {
        let mut seen_files = std::collections::BTreeSet::new();
        let mut prepared_files = Vec::new();
        let mut unparsed = Vec::new();

        for (lang_name, rules) in compiled_by_lang {
            let language = resolve_language(lang_name)?;
            let files = collect_batch_source_files(search_root, language)?;
            seen_files.extend(files.iter().cloned());

            let file_results: Vec<Result<Option<PreparedRewriteFile>>> = files
                .par_iter()
                .map(|file| Self::plan_file_batch_rewrites_prepared(rules, language, file))
                .collect();

            prepared_files.extend(UnparsedFiles::split(file_results, &mut unparsed)?);
        }

        Ok((seen_files.len(), prepared_files, unparsed))
    }

    fn plan_file_rewrites_prepared(
        pattern: &Pattern,
        tsx_pattern: Option<&Pattern>,
        tsx_only: bool,
        replacement: &str,
        lang: SupportLang,
        file: &Path,
    ) -> Result<Option<PreparedRewriteFile>> {
        let file_lang = ast_language_for_file(lang, file);
        if tsx_only && file_lang != SupportLang::Tsx {
            return Ok(None);
        }
        let target = crate::safe_write::open_target_or_mcp_primary(file)?;
        let rewrite_source = load_rewrite_source(file, &target)?;
        drop(target);
        let Some(rewrite_source) = rewrite_source else {
            return Ok(None);
        };
        let file_owned = file.to_path_buf();
        let bom_len = rewrite_source.bom_len;
        let planned_mtime_ns = rewrite_source.planned_mtime_ns;
        let planned_file_sha256 = rewrite_source.planned_file_sha256.clone();
        let edits = {
            let source = rewrite_source.ast_source();
            if source.is_empty() {
                return Ok(None);
            }

            let active_pattern = if file_lang == SupportLang::Tsx {
                tsx_pattern.unwrap_or(pattern)
            } else {
                pattern
            };
            let ast = file_lang.ast_grep(source);
            let mut line_starts: Option<Vec<usize>> = None;
            let mut edits = Vec::new();

            for matched in ast.root().find_all(active_pattern.clone()) {
                let ls = line_starts.get_or_insert_with(|| build_line_starts(source));
                // Only the span the pattern matched: trailing nodes it never named are kept.
                let byte_range = matched_span(file, active_pattern, &matched)?;
                ensure_valid_utf8_range(source, file, &byte_range)?;
                let original_text = source[byte_range.clone()].to_string();
                let metavar_env = extract_metavar_env(source, matched.get_env());
                let replacement_text = render::render_replacement(source, &matched, replacement);

                edits.push(RewriteEdit {
                    id: String::new(),
                    file: file_owned.clone(),
                    planned_mtime_ns,
                    planned_file_sha256: Some(planned_file_sha256.clone()),
                    expected_file_sha256: None,
                    line: line_number_for_byte(ls, byte_range.start),
                    byte_range: (byte_range.start + bom_len)..(byte_range.end + bom_len),
                    original_text,
                    replacement_text,
                    metavar_env,
                });
            }

            edits
        };

        if edits.is_empty() {
            return Ok(None);
        }

        Ok(Some(PreparedRewriteFile {
            file: file_owned,
            original_source: rewrite_source.original_source,
            original_sha256: planned_file_sha256,
            original_mtime_ns: planned_mtime_ns,
            edits,
        }))
    }

    fn plan_file_batch_rewrites_prepared(
        rewrites: &[CompiledBatchRewrite],
        lang: SupportLang,
        file: &Path,
    ) -> Result<Option<PreparedRewriteFile>> {
        let target = crate::safe_write::open_target_or_mcp_primary(file)?;
        let rewrite_source = load_rewrite_source(file, &target)?;
        drop(target);
        let Some(rewrite_source) = rewrite_source else {
            return Ok(None);
        };
        let file_owned = file.to_path_buf();
        let bom_len = rewrite_source.bom_len;
        let planned_mtime_ns = rewrite_source.planned_mtime_ns;
        let planned_file_sha256 = rewrite_source.planned_file_sha256.clone();
        let edits = {
            let source = rewrite_source.ast_source();
            if source.is_empty() {
                return Ok(None);
            }

            let file_lang = ast_language_for_file(lang, file);
            let ast = file_lang.ast_grep(source);
            let mut line_starts: Option<Vec<usize>> = None;
            let mut edits = Vec::new();

            for rewrite in rewrites {
                if rewrite.tsx_only && file_lang != SupportLang::Tsx {
                    continue;
                }
                let active_pattern = if file_lang == SupportLang::Tsx {
                    rewrite.tsx_pattern.as_ref().unwrap_or(&rewrite.pattern)
                } else {
                    &rewrite.pattern
                };
                for matched in ast.root().find_all(active_pattern.clone()) {
                    let ls = line_starts.get_or_insert_with(|| build_line_starts(source));
                    // Only the span the pattern matched: trailing nodes it never named are kept.
                    let byte_range = matched_span(file, active_pattern, &matched)?;
                    ensure_valid_utf8_range(source, file, &byte_range)?;
                    let original_text = source[byte_range.clone()].to_string();
                    let metavar_env = extract_metavar_env(source, matched.get_env());
                    let replacement_text =
                        render::render_replacement(source, &matched, &rewrite.replacement);

                    edits.push(RewriteEdit {
                        id: String::new(),
                        file: file_owned.clone(),
                        planned_mtime_ns,
                        planned_file_sha256: Some(planned_file_sha256.clone()),
                        expected_file_sha256: None,
                        line: line_number_for_byte(ls, byte_range.start),
                        byte_range: (byte_range.start + bom_len)..(byte_range.end + bom_len),
                        original_text,
                        replacement_text,
                        metavar_env,
                    });
                }
            }

            edits
        };

        if edits.is_empty() {
            return Ok(None);
        }

        Ok(Some(PreparedRewriteFile {
            file: file_owned,
            original_source: rewrite_source.original_source,
            original_sha256: planned_file_sha256,
            original_mtime_ns: planned_mtime_ns,
            edits,
        }))
    }

    fn search_file_static_with_status(
        pattern: &CompiledAstPattern,
        lang: SupportLang,
        prefilter_literal: Option<&str>,
        file: &Path,
    ) -> Result<(Vec<AstMatch>, Option<AstSkip>)> {
        let source = match load_search_source_status(file)? {
            AstSourceLoad::Loaded(source) => source,
            AstSourceLoad::SkippedEmptyOrBinary => return Ok((Vec::new(), None)),
            AstSourceLoad::Oversized => return Ok((Vec::new(), Some(AstSkip::Oversized))),
            AstSourceLoad::Utf16 => return Ok((Vec::new(), Some(AstSkip::Utf16))),
        };
        if prefilter_literal.is_some_and(|literal| !source.contains(literal)) {
            return Ok((Vec::new(), None));
        }

        let file_lang = ast_language_for_file(lang, file);
        if pattern.tsx_only && file_lang != SupportLang::Tsx {
            return Ok((Vec::new(), None));
        }
        let active_pattern = if file_lang == SupportLang::Tsx {
            pattern.tsx_pattern.as_ref().unwrap_or(&pattern.pattern)
        } else {
            &pattern.pattern
        };
        let ast = file_lang.ast_grep(&source);
        let file_owned = file.to_path_buf();
        let mut line_starts: Option<Vec<usize>> = None;
        let mut matches = Vec::new();

        for matched in ast.root().find_all(active_pattern.clone()) {
            let ls = line_starts.get_or_insert_with(|| build_line_starts(&source));
            matches.push(build_match(&file_owned, &source, ls, matched));
        }

        if let Some(fallback) = &pattern.rust_function_signature_fallback {
            let ls = line_starts.get_or_insert_with(|| build_line_starts(&source));
            for fallback_match in
                collect_rust_function_signature_matches(fallback, ast.root(), file, &source, ls)
            {
                if !matches.iter().any(|existing| {
                    existing.candidate.byte_range == fallback_match.candidate.byte_range
                }) {
                    matches.push(fallback_match);
                }
            }
        }

        Ok((matches, None))
    }

    fn search_file_for_cli_static_with_status(
        pattern: &CompiledAstPattern,
        lang: SupportLang,
        prefilter_literal: Option<&str>,
        file: &Path,
    ) -> Result<(Vec<AstCliMatch>, Option<AstSkip>)> {
        let source = match load_search_source_status(file)? {
            AstSourceLoad::Loaded(source) => source,
            AstSourceLoad::SkippedEmptyOrBinary => return Ok((Vec::new(), None)),
            AstSourceLoad::Oversized => return Ok((Vec::new(), Some(AstSkip::Oversized))),
            AstSourceLoad::Utf16 => return Ok((Vec::new(), Some(AstSkip::Utf16))),
        };
        if prefilter_literal.is_some_and(|literal| !source.contains(literal)) {
            return Ok((Vec::new(), None));
        }

        let file_lang = ast_language_for_file(lang, file);
        if pattern.tsx_only && file_lang != SupportLang::Tsx {
            return Ok((Vec::new(), None));
        }
        let active_pattern = if file_lang == SupportLang::Tsx {
            pattern.tsx_pattern.as_ref().unwrap_or(&pattern.pattern)
        } else {
            &pattern.pattern
        };
        let ast = file_lang.ast_grep(&source);
        let mut line_starts: Option<Vec<usize>> = None;
        let mut matches = Vec::new();

        for matched in ast.root().find_all(active_pattern.clone()) {
            let ls = line_starts.get_or_insert_with(|| build_line_starts(&source));
            let byte_range = matched.range();
            matches.push(AstCliMatch {
                line: line_number_for_byte(ls, byte_range.start),
                start_byte: byte_range.start,
                end_byte: byte_range.end,
                matched_text: matched.text().to_string(),
            });
        }

        if let Some(fallback) = &pattern.rust_function_signature_fallback {
            let ls = line_starts.get_or_insert_with(|| build_line_starts(&source));
            for fallback_match in
                collect_rust_function_signature_matches(fallback, ast.root(), file, &source, ls)
            {
                if !matches.iter().any(|existing| {
                    existing.start_byte == fallback_match.candidate.byte_range.start
                        && existing.end_byte == fallback_match.candidate.byte_range.end
                }) {
                    matches.push(AstCliMatch {
                        line: fallback_match.line,
                        start_byte: fallback_match.candidate.byte_range.start,
                        end_byte: fallback_match.candidate.byte_range.end,
                        matched_text: fallback_match.matched_text,
                    });
                }
            }
        }

        Ok((matches, None))
    }
}

mod helpers;
mod render;
mod rewrite;
mod stats;
use helpers::*;
pub(crate) use helpers::{collect_source_files, file_matches_language, has_utf16_bom};
pub use helpers::{
    load_search_source_status, load_search_source_status_with_limit, resolve_language,
    AstSourceLoad,
};
use rewrite::*;
use stats::AstSkip;
pub use stats::{format_oversized_ast_warning, format_utf16_ast_warning, AstSearchStats};

/// The supported language of a single file, by its extension.
pub fn language_of_file(path: &Path) -> Option<&'static str> {
    let extension = path.extension()?.to_str()?.to_ascii_lowercase();
    // `.tsx` is its own grammar, so it is asked before TypeScript, which also lists it.
    [
        (SupportLang::Tsx, "tsx"),
        (SupportLang::Python, "python"),
        (SupportLang::JavaScript, "javascript"),
        (SupportLang::TypeScript, "typescript"),
        (SupportLang::Rust, "rust"),
    ]
    .into_iter()
    .find(|(lang, _)| {
        ast_language_type_spec(*lang).is_ok_and(|(_, list)| list.contains(&extension.as_str()))
    })
    .filter(|_| path.is_file())
    .map(|(_, name)| name)
}

pub(crate) fn ast_language_for_file(lang: SupportLang, file: &Path) -> SupportLang {
    if lang == SupportLang::TypeScript
        && file
            .extension()
            .and_then(|ext| ext.to_str())
            .is_some_and(|ext| ext.eq_ignore_ascii_case("tsx"))
    {
        return SupportLang::Tsx;
    }
    lang
}

fn compile_tsx_pattern_if_applicable(pattern: &str, language: SupportLang) -> Option<Pattern> {
    if language != SupportLang::TypeScript {
        return None;
    }
    Pattern::try_new(pattern, SupportLang::Tsx)
        .ok()
        .filter(|compiled| !compiled.has_error())
}

fn compile_tsx_fallback_only(pattern: &str, language: SupportLang) -> Option<Pattern> {
    compile_tsx_pattern_if_applicable(pattern, language)
}

fn tsx_only_compiled_pattern(tsx: Pattern) -> CompiledAstPattern {
    CompiledAstPattern {
        pattern: tsx.clone(),
        tsx_pattern: Some(tsx),
        tsx_only: true,
        rust_function_signature_fallback: None,
    }
}

pub(super) fn compile_rewrite_pattern_with_tsx_fallback(
    pattern: &str,
    replacement: &str,
    language: SupportLang,
) -> Result<(Pattern, Option<Pattern>, bool)> {
    let ts_attempt = Pattern::try_new(pattern, language);
    match ts_attempt {
        Ok(compiled_pattern) if !compiled_pattern.has_error() => {
            render::ensure_template_vars_captured(pattern, &compiled_pattern, replacement)?;
            let tsx_pattern = compile_tsx_pattern_if_applicable(pattern, language);
            Ok((compiled_pattern, tsx_pattern, false))
        }
        Ok(_) | Err(_) if language == SupportLang::TypeScript => {
            if let Some(tsx) = compile_tsx_fallback_only(pattern, language) {
                render::ensure_template_vars_captured(pattern, &tsx, replacement)?;
                return Ok((tsx.clone(), Some(tsx), true));
            }
            match ts_attempt {
                Err(err) => Err(anyhow::anyhow!("Invalid pattern: {err}")),
                Ok(_) => anyhow::bail!("Invalid pattern: parse error"),
            }
        }
        Err(err) => Err(anyhow::anyhow!("Invalid pattern: {err}")),
        Ok(_) => anyhow::bail!("Invalid pattern: parse error"),
    }
}
#[doc(hidden)]
pub use rewrite::{refresh_expected_file_sha256, refresh_filtered_expected_sha256, UnparsedFiles};

#[cfg(test)]
mod discovery_parity_tests {
    use super::*;
    use std::fs;
    use tempfile::tempdir;

    fn write_fixture(dir: &Path, relative_path: &str, contents: &str) -> PathBuf {
        let path = dir.join(relative_path);
        fs::write(&path, contents).unwrap();
        path
    }

    fn search_type_matches(path: &Path, lang: SupportLang) -> bool {
        build_ast_search_types(lang)
            .unwrap()
            .matched(path, false)
            .is_whitelist()
    }

    #[test]
    fn rgignore_excludes_generated_file_from_search_and_rewrites() {
        let dir = tempdir().unwrap();
        let kept = write_fixture(dir.path(), "app.py", "foo()\n");
        let generated = write_fixture(dir.path(), "generated.py", "foo()\n");
        fs::write(dir.path().join(".rgignore"), "generated.py\n").unwrap();

        let backend = AstBackend::new();
        let search_matches = backend
            .search_for_cli("foo()", "python", dir.path().to_str().unwrap())
            .unwrap();
        let matched_paths: Vec<PathBuf> =
            search_matches.into_iter().map(|entry| entry.file).collect();
        assert_eq!(matched_paths, vec![kept.clone()]);

        let plan = backend
            .plan_and_apply("foo()", "bar()", "python", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(plan.total_files_scanned, 1);
        assert_eq!(fs::read_to_string(&kept).unwrap(), "bar()\n");
        assert_eq!(fs::read_to_string(&generated).unwrap(), "foo()\n");

        let rules = vec![BatchRewriteRule {
            pattern: "bar()".to_string(),
            replacement: "baz()".to_string(),
            lang: "python".to_string(),
        }];
        let batch_plan = backend
            .plan_and_apply_batch(&rules, dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(batch_plan.total_files_scanned, 1);
        assert_eq!(fs::read_to_string(&kept).unwrap(), "baz()\n");
        assert_eq!(fs::read_to_string(&generated).unwrap(), "foo()\n");
    }

    #[test]
    fn rewrite_discovery_matches_search_supported_extensions() {
        let dir = tempdir().unwrap();
        let pyw = write_fixture(dir.path(), "gui.pyw", "foo()\n");
        let py_upper = write_fixture(dir.path(), "UPPER.PY", "foo()\n");
        let py_mixed = write_fixture(dir.path(), "Widget.Py", "foo()\n");
        let tsx = write_fixture(dir.path(), "component.tsx", "foo();\n");
        let ts_upper = write_fixture(dir.path(), "TYPES.TS", "foo();\n");
        let js_upper = write_fixture(dir.path(), "SCRIPT.JS", "foo();\n");
        let rs_upper = write_fixture(dir.path(), "LIB.RS", "foo();\n");

        for (path, lang) in [
            (&pyw, SupportLang::Python),
            (&py_upper, SupportLang::Python),
            (&py_mixed, SupportLang::Python),
            (&tsx, SupportLang::TypeScript),
            (&ts_upper, SupportLang::TypeScript),
            (&js_upper, SupportLang::JavaScript),
            (&rs_upper, SupportLang::Rust),
        ] {
            assert!(
                search_type_matches(path, lang),
                "search types must include {}",
                path.display()
            );
            assert!(
                file_matches_language(path, lang),
                "rewrite predicate must include {}",
                path.display()
            );
        }

        let mut expected_py = vec![pyw.clone(), py_upper.clone(), py_mixed.clone()];
        expected_py.sort_unstable();
        assert_eq!(
            collect_source_files(dir.path(), SupportLang::Python).unwrap(),
            expected_py
        );

        let mut expected_ts = vec![tsx.clone(), ts_upper.clone()];
        expected_ts.sort_unstable();
        assert_eq!(
            collect_source_files(dir.path(), SupportLang::TypeScript).unwrap(),
            expected_ts
        );

        assert_eq!(
            collect_source_files(dir.path(), SupportLang::JavaScript).unwrap(),
            vec![js_upper]
        );
        assert_eq!(
            collect_source_files(dir.path(), SupportLang::Rust).unwrap(),
            vec![rs_upper]
        );

        let backend = AstBackend::new();
        backend
            .plan_and_apply("foo()", "bar()", "python", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(fs::read_to_string(&pyw).unwrap(), "bar()\n");
        assert_eq!(fs::read_to_string(&py_upper).unwrap(), "bar()\n");
        assert_eq!(fs::read_to_string(&py_mixed).unwrap(), "bar()\n");
        backend
            .plan_and_apply("foo()", "bar()", "typescript", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(fs::read_to_string(&tsx).unwrap(), "bar();\n");
        assert_eq!(fs::read_to_string(&ts_upper).unwrap(), "bar();\n");
    }

    #[test]
    fn tsx_jsx_call_site_is_searched_and_rewritten_with_tsx_grammar() {
        let dir = tempdir().unwrap();
        let component = write_fixture(
            dir.path(),
            "component.tsx",
            "export const H = () => (<b>{foo(2)}</b>);\n",
        );
        let backend = AstBackend::new();

        let matches = backend
            .search("foo($A)", "typescript", dir.path().to_str().unwrap())
            .unwrap();
        assert_eq!(matches.len(), 1, "expected JSX call site match in .tsx");
        assert_eq!(matches[0].matched_text, "foo(2)");

        let plan = backend
            .plan_and_apply(
                "foo($A)",
                "bar($A)",
                "typescript",
                dir.path().to_str().unwrap(),
            )
            .unwrap();
        assert_eq!(plan.total_edits, 1);
        assert_eq!(
            fs::read_to_string(&component).unwrap(),
            "export const H = () => (<b>{bar(2)}</b>);\n"
        );
    }
}
