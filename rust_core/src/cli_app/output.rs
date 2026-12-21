#![allow(unused_imports, dead_code)]
use crate::native_multi_pattern::collect_native_multi_pattern_matches;
use crate::validation_rollback::{
    collect_validation_rollback_snapshots, emit_rollback_status,
    restore_validation_rollback_snapshots, retained_validation_targets, ValidationRollbackSummary,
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
    AstBackend, AstMatch, AstMetaVariables, BatchRewritePlan, BatchRewriteRule,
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
    structured_output_path_str, NativeSearchConfig, SearchStats,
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

/// Task 276 task 6: the ONE predicate for "this walk did not finish".
///
/// `None` means "this route observed no walk of its own, so it cannot report a count" -- NEVER
/// "complete". Only a `Some(count)` above zero is an affirmative incompleteness claim.
///
/// Both the envelope fields below AND the exit code read this, so a route cannot say
/// `result_incomplete: true` in its payload and then exit 0. That divergence was the shape of
/// task 6: the disclosure and the exit code were derived independently, so one twin could ship
/// without the other.
pub(crate) fn walk_was_incomplete(incomplete_paths: Option<usize>) -> bool {
    matches!(incomplete_paths, Some(count) if count > 0)
}

/// Task 276: turn a walk-error count into the three envelope fields.
///
/// ONE place, so the `--json` envelope and the `--ndjson` summary cannot drift -- the #276
/// family is a long record of one route disclosing while its twin stayed silent.
pub(crate) fn incomplete_envelope_fields_with_class(
    incomplete_paths: Option<usize>,
    reason_class: &'static str,
) -> (Option<bool>, Option<&'static str>, Option<usize>) {
    if walk_was_incomplete(incomplete_paths) {
        return (Some(true), Some(reason_class), incomplete_paths);
    }
    (None, None, None)
}

pub(crate) fn incomplete_envelope_fields(
    incomplete_paths: Option<usize>,
) -> (Option<bool>, Option<&'static str>, Option<usize>) {
    incomplete_envelope_fields_with_class(incomplete_paths, "unreadable_path")
}

pub(crate) fn warn_ast_oversized_files(oversized_files: usize) {
    if oversized_files > 0 {
        eprintln!(
            "{}",
            tensor_grep_rs::backend_ast::format_oversized_ast_warning(oversized_files)
        );
    }
}

fn distinct_non_context_match_count(matches: &[SearchMatchJson]) -> usize {
    let mut seen = std::collections::HashSet::<(&str, usize)>::new();
    for matched in matches {
        if matched.kind == Some("context") {
            continue;
        }
        seen.insert((matched.file.as_str(), matched.line));
    }
    seen.len()
}

pub(crate) fn emit_ast_json_search_results(
    pattern: &str,
    path: &str,
    matches: Vec<SearchMatchJson>,
    oversized_files: usize,
    path_was_implicit: bool,
    ast_context: (&str, Option<&str>),
) -> anyhow::Result<()> {
    let total_matches = matches.iter().filter(|m| m.kind != Some("context")).count();
    let scope_fields = defaulted_scope_fields(path_was_implicit, total_matches);
    emit_json_search_results_inner(
        RoutingDecision::ast(),
        pattern,
        path,
        &[],
        matches,
        (oversized_files > 0).then_some(oversized_files),
        "scan_limit",
        scope_fields,
        None,
        Some(ast_context),
        false,
    )
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn emit_json_search_results(
    decision: RoutingDecision,
    pattern: &str,
    path: &str,
    requested_gpu_device_ids: &[i32],
    matches: Vec<SearchMatchJson>,
    incomplete_paths: Option<usize>,
    path_was_implicit: bool,
    binary_match_files: Option<usize>,
    ast_context: Option<(&str, Option<&str>)>,
    count_occurrences: bool,
) -> anyhow::Result<()> {
    let total_matches = if ast_context.is_some() || count_occurrences {
        matches.iter().filter(|m| m.kind != Some("context")).count()
    } else {
        distinct_non_context_match_count(&matches)
    };
    let scope_fields = defaulted_scope_fields(
        path_was_implicit,
        total_matches.saturating_add(binary_match_files.unwrap_or_default()),
    );
    emit_json_search_results_inner(
        decision,
        pattern,
        path,
        requested_gpu_device_ids,
        matches,
        incomplete_paths,
        "unreadable_path",
        scope_fields,
        binary_match_files,
        ast_context,
        count_occurrences,
    )
}

#[allow(clippy::too_many_arguments)]
fn emit_json_search_results_inner(
    decision: RoutingDecision,
    pattern: &str,
    path: &str,
    requested_gpu_device_ids: &[i32],
    matches: Vec<SearchMatchJson>,
    incomplete_paths: Option<usize>,
    reason_class: &'static str,
    scope_fields: (Option<bool>, Option<&'static str>),
    binary_match_files: Option<usize>,
    ast_context: Option<(&str, Option<&str>)>,
    count_occurrences: bool,
) -> anyhow::Result<()> {
    let (ast_lang, ast_selector) = ast_context.map_or((None, None), |(l, s)| (Some(l), s));
    let proof_fields = gpu_proof_fields(
        requested_gpu_device_ids,
        decision.routing_backend(),
        decision.sidecar_used(),
    );
    let mut match_counts_by_file = std::collections::BTreeMap::<String, usize>::new();
    let mut seen_lines_by_file = std::collections::HashSet::<(&str, usize)>::new();
    for matched in &matches {
        if matched.kind == Some("context") {
            continue;
        }
        if ast_context.is_none()
            && !count_occurrences
            && !seen_lines_by_file.insert((matched.file.as_str(), matched.line))
        {
            continue;
        }
        *match_counts_by_file
            .entry(matched.file.clone())
            .or_insert(0) += 1;
    }
    let total_matches: usize = match_counts_by_file.values().sum();
    let matched_file_paths = match_counts_by_file.keys().cloned().collect::<Vec<_>>();
    let (result_incomplete, incomplete_reason_class, incomplete_paths_count) =
        incomplete_envelope_fields_with_class(incomplete_paths, reason_class);
    let (path_was_defaulted, scope_note) = scope_fields;
    let payload = SearchResultJson {
        version: JSON_OUTPUT_VERSION,
        routing_backend: decision.routing_backend(),
        routing_reason: decision.reason,
        sidecar_used: decision.sidecar_used(),
        requested_gpu_device_ids: requested_gpu_device_ids.to_vec(),
        routing_gpu_device_ids: Vec::new(),
        gpu_evidence_status: proof_fields.gpu_evidence_status,
        gpu_proof: proof_fields.gpu_proof,
        native_gpu_unavailable: proof_fields.native_gpu_unavailable,
        not_gpu_proof_reason: proof_fields.not_gpu_proof_reason,
        query: pattern,
        path,
        total_files: matched_file_paths.len(),
        total_matches,
        matched_file_paths,
        match_counts_by_file,
        remediation: ast_run_remediation::json_for_search(pattern, total_matches, decision.reason),
        advisory_hints: ast_run_remediation::python_return_type_advisory_for_json(
            ast_lang,
            ast_selector,
            pattern,
            path,
            &matches,
        ),
        matches,
        result_incomplete,
        incomplete_reason_class,
        incomplete_paths_count,
        path_was_defaulted,
        scope_note,
        binary_match_files,
    };

    println!("{}", serde_json::to_string(&payload)?);
    Ok(())
}

pub(crate) fn unique_line_matches(matches: &[SearchMatchJson]) -> Vec<SearchMatchJson> {
    let mut seen = std::collections::BTreeSet::new();
    let mut unique = Vec::new();
    for matched in matches {
        if matched.kind == Some("context") {
            continue;
        }
        // `raw`, not `text` (task #266): two matches with genuinely different non-UTF-8 content
        // both report `text: None`, so keying on `text` would wrongly collapse them into a
        // single deduped entry -- `raw` is the byte-exact source of truth every producer
        // populates, valid-UTF-8 or not.
        let key = (matched.file.clone(), matched.line, matched.raw.clone());
        if seen.insert(key) {
            let mut deduped = matched.clone();
            deduped.pattern_id = None;
            deduped.pattern_text = None;
            unique.push(deduped);
        }
    }
    unique
}

/// Writes each matched line's raw bytes directly to stdout (never through `println!`/`Display`
/// on `matched.text`), so a genuinely non-UTF-8 match -- reachable via the multi-pattern native
/// path and, since task #273, the CUDA-gated GPU-native path -- prints byte-for-byte instead of
/// via a lossy `Option<String>` unwrap (task #266: the same byte-fidelity guarantee
/// `append_standard_match_bytes` gives the single-pattern native emitter, extended to this shared
/// plain-text writer).
///
/// A closed output pipe (`tg ... | head -1`) is a normal, expected termination and returns
/// `Ok(())` quietly; any OTHER write failure (disk full, I/O error) is a real error and is
/// propagated rather than silently swallowed. `emit_count_search_matches` below applies the
/// identical rule, so the two plain-text emitters no longer disagree on write-failure behavior.
fn should_emit_with_filename(
    path: &str,
    unique: &[SearchMatchJson],
    force_with_filename: bool,
) -> bool {
    force_with_filename
        || unique
            .iter()
            .map(|matched| matched.file.as_str())
            .collect::<std::collections::BTreeSet<_>>()
            .len()
            > 1
        || Path::new(path).is_dir()
}

pub(crate) fn emit_plain_search_matches_with_line_number(
    path: &str,
    matches: &[SearchMatchJson],
    line_number: bool,
    force_with_filename: bool,
) -> anyhow::Result<()> {
    let unique = unique_line_matches(matches);
    let with_filename = should_emit_with_filename(path, &unique, force_with_filename);
    let stdout = io::stdout();
    let mut stdout = stdout.lock();
    for matched in unique {
        let mut line = Vec::with_capacity(matched.raw.len() + matched.file.len() + 32);
        match (with_filename, line_number) {
            (true, true) => {
                write!(line, "{}:{}:", matched.file, matched.line)?;
            }
            (true, false) => {
                write!(line, "{}:", matched.file)?;
            }
            (false, true) => {
                write!(line, "{}:", matched.line)?;
            }
            (false, false) => {}
        }
        line.extend_from_slice(&matched.raw);
        line.push(b'\n');
        if let Err(err) = stdout.write_all(&line) {
            if err.kind() == io::ErrorKind::BrokenPipe {
                return Ok(());
            }
            return Err(err.into());
        }
    }
    Ok(())
}

/// Same closed-pipe-is-quiet / other-errors-propagate rule as
/// `emit_plain_search_matches_with_line_number` above (task #266 cleanup): this used to be bare
/// `println!`, which PANICS on any write failure (the stdlib `print!`/`println!` macros
/// `.expect(...)` internally) -- including the routine closed-pipe case every other emitter in
/// this file already handles quietly.
pub(crate) fn emit_count_search_matches(
    path: &str,
    matches: &[SearchMatchJson],
    force_with_filename: bool,
    count_occurrences: bool,
) -> anyhow::Result<()> {
    let counted: Vec<SearchMatchJson> = if count_occurrences {
        matches
            .iter()
            .filter(|m| m.kind != Some("context"))
            .cloned()
            .collect()
    } else {
        unique_line_matches(matches)
    };
    let with_filename = should_emit_with_filename(path, &counted, force_with_filename);
    let mut counts = std::collections::BTreeMap::<String, usize>::new();
    for matched in counted {
        *counts.entry(matched.file).or_default() += 1;
    }

    let stdout = io::stdout();
    let mut stdout = stdout.lock();
    let write_result = if with_filename {
        counts
            .into_iter()
            .try_for_each(|(file, count)| writeln!(stdout, "{file}:{count}"))
    } else {
        writeln!(stdout, "{}", counts.values().copied().next().unwrap_or(0))
    };
    if let Err(err) = write_result {
        if err.kind() == io::ErrorKind::BrokenPipe {
            return Ok(());
        }
        return Err(err.into());
    }
    Ok(())
}

#[cfg(feature = "cuda")]
pub(crate) fn gpu_native_match_json_entries(
    stats: &GpuNativeSearchStats,
) -> anyhow::Result<Vec<SearchMatchJson>> {
    // Preserve raw bytes and fail closed on non-UTF-8 paths; lossy conversion corrupts
    // structured output. CUDA CI type-checks these targets with `--all-targets` but does not
    // execute the CUDA-gated tests.
    stats
        .matches
        .iter()
        .map(|matched| {
            let (text, bytes) = native_json_text_fields(&matched.raw);
            let text = text.map(str::to_string);
            Ok(SearchMatchJson {
                file: structured_output_path_str(&matched.path)?,
                line: matched.line_number,
                text,
                bytes,
                raw: matched.raw.clone(),
                range: None,
                meta_variables: None,
                pattern_id: (stats.pattern_count > 1).then_some(matched.pattern_id),
                pattern_text: (stats.pattern_count > 1).then(|| matched.pattern_text.clone()),
                kind: None,
            })
        })
        .collect()
}

#[cfg(feature = "cuda")]
pub(crate) fn render_gpu_native_json_string(
    decision: RoutingDecision,
    params: &GpuSearchParams<'_>,
    stats: &GpuNativeSearchStats,
    scope_fields: (Option<bool>, Option<&'static str>),
) -> anyhow::Result<String> {
    let matches = gpu_native_match_json_entries(stats)?;
    let total_matches = distinct_non_context_match_count(&matches);
    render_gpu_native_json_string_with_matches(
        decision,
        params,
        stats,
        matches,
        total_matches,
        scope_fields,
    )
}

#[cfg(feature = "cuda")]
fn render_gpu_native_json_string_with_matches(
    decision: RoutingDecision,
    params: &GpuSearchParams<'_>,
    stats: &GpuNativeSearchStats,
    matches: Vec<SearchMatchJson>,
    total_matches: usize,
    scope_fields: (Option<bool>, Option<&'static str>),
) -> anyhow::Result<String> {
    let proof_fields = gpu_proof_fields(
        params.gpu_device_ids,
        decision.routing_backend(),
        decision.sidecar_used(),
    );
    // Task 316. Reuse the helper the CPU envelopes use rather than re-deriving the triple here:
    // re-deriving truncation locally is the exact defect class this campaign closes (task 332
    // found 3 of 3 repo_map gates deadline-blind for that reason), and `walk_was_incomplete`
    // below reads the SAME `Some(stats.walk_errors)` so the payload and the exit code cannot
    // disagree.
    let (result_incomplete, incomplete_reason_class, incomplete_paths_count) =
        incomplete_envelope_fields(Some(stats.walk_errors));
    let (path_was_defaulted, scope_note) = scope_fields;
    let payload = GpuNativeSearchResultJson {
        version: JSON_OUTPUT_VERSION,
        routing_backend: decision.routing_backend(),
        routing_reason: decision.reason,
        sidecar_used: decision.sidecar_used(),
        query: params.query,
        path: params.path,
        total_matches,
        total_files: stats.matched_files,
        requested_gpu_device_ids: params.gpu_device_ids.to_vec(),
        routing_gpu_device_ids: stats
            .selected_devices
            .iter()
            .map(|device| device.device_id)
            .collect(),
        gpu_evidence_status: proof_fields.gpu_evidence_status,
        gpu_proof: proof_fields.gpu_proof,
        native_gpu_unavailable: proof_fields.native_gpu_unavailable,
        not_gpu_proof_reason: proof_fields.not_gpu_proof_reason,
        result_incomplete,
        incomplete_reason_class,
        incomplete_paths_count,
        path_was_defaulted,
        scope_note,
        pipeline: &stats.pipeline,
        matches,
    };

    Ok(serde_json::to_string_pretty(&payload)?)
}

#[cfg(feature = "cuda")]
pub(crate) fn emit_gpu_native_json_results(
    decision: RoutingDecision,
    params: &GpuSearchParams<'_>,
    stats: &GpuNativeSearchStats,
) -> anyhow::Result<()> {
    let matches = gpu_native_match_json_entries(stats)?;
    let total_matches = distinct_non_context_match_count(&matches);
    let scope_fields = defaulted_scope_fields(params.path_was_implicit, total_matches);
    println!(
        "{}",
        render_gpu_native_json_string_with_matches(
            decision,
            params,
            stats,
            matches,
            total_matches,
            scope_fields,
        )?
    );
    Ok(())
}

#[cfg(feature = "cuda")]
fn unique_gpu_native_matches<'a>(
    matches: &'a [tensor_grep_rs::gpu_native::GpuNativeSearchMatch],
) -> Vec<&'a tensor_grep_rs::gpu_native::GpuNativeSearchMatch> {
    let mut seen = BTreeSet::<(&Path, usize, &[u8])>::new();
    let mut unique = Vec::new();
    for matched in matches {
        if seen.insert((
            matched.path.as_path(),
            matched.line_number,
            matched.raw.as_slice(),
        )) {
            unique.push(matched);
        }
    }
    unique
}

#[cfg(feature = "cuda")]
fn should_emit_gpu_native_with_filename(
    path: &str,
    unique: &[&tensor_grep_rs::gpu_native::GpuNativeSearchMatch],
) -> bool {
    unique
        .iter()
        .map(|matched| matched.path.as_path())
        .collect::<BTreeSet<_>>()
        .len()
        > 1
        || Path::new(path).is_dir()
}

#[cfg(feature = "cuda")]
fn write_gpu_native_plain_results(
    path: &str,
    stats: &GpuNativeSearchStats,
    line_number: bool,
    out: &mut impl Write,
) -> anyhow::Result<()> {
    let unique = unique_gpu_native_matches(&stats.matches);
    let with_filename = should_emit_gpu_native_with_filename(path, &unique);
    for matched in unique {
        let display_file = matched.path.to_string_lossy();
        let mut line = Vec::with_capacity(matched.raw.len() + display_file.len() + 32);
        match (with_filename, line_number) {
            (true, true) => {
                write!(line, "{display_file}:{}:", matched.line_number)?;
            }
            (true, false) => {
                write!(line, "{display_file}:")?;
            }
            (false, true) => {
                write!(line, "{}:", matched.line_number)?;
            }
            (false, false) => {}
        }
        line.extend_from_slice(&matched.raw);
        line.push(b'\n');
        if let Err(err) = out.write_all(&line) {
            if err.kind() == io::ErrorKind::BrokenPipe {
                return Ok(());
            }
            return Err(err.into());
        }
    }
    Ok(())
}

#[cfg(feature = "cuda")]
fn write_gpu_native_count_results(
    path: &str,
    stats: &GpuNativeSearchStats,
    out: &mut impl Write,
) -> anyhow::Result<()> {
    let unique = unique_gpu_native_matches(&stats.matches);
    let with_filename = should_emit_gpu_native_with_filename(path, &unique);
    let mut counts = BTreeMap::<&Path, usize>::new();
    for matched in unique {
        *counts.entry(matched.path.as_path()).or_default() += 1;
    }

    let write_result = if with_filename {
        counts
            .into_iter()
            .try_for_each(|(file, count)| writeln!(out, "{}:{count}", file.to_string_lossy()))
    } else {
        writeln!(out, "{}", counts.values().copied().next().unwrap_or(0))
    };
    if let Err(err) = write_result {
        if err.kind() == io::ErrorKind::BrokenPipe {
            return Ok(());
        }
        return Err(err.into());
    }
    Ok(())
}

#[cfg(feature = "cuda")]
pub(crate) fn emit_gpu_native_plain_results(
    params: &GpuSearchParams<'_>,
    stats: &GpuNativeSearchStats,
) -> anyhow::Result<()> {
    // Task #131 F3: thread the real, derived `params.line_number` value through instead of
    // hardcoding `line_number: true`. Deduplicate and count by `&Path` so colliding lossy
    // display strings on non-UTF-8 Unix filenames cannot merge matches or counts.
    let stdout = io::stdout();
    let mut stdout = stdout.lock();
    write_gpu_native_plain_results(params.path, stats, params.line_number, &mut stdout)
}

#[cfg(feature = "cuda")]
pub(crate) fn emit_gpu_native_count_results(
    params: &GpuSearchParams<'_>,
    stats: &GpuNativeSearchStats,
) -> anyhow::Result<()> {
    let stdout = io::stdout();
    let mut stdout = stdout.lock();
    write_gpu_native_count_results(params.path, stats, &mut stdout)
}

#[cfg(feature = "cuda")]
pub(crate) fn emit_gpu_native_verbose(stats: &GpuNativeSearchStats) {
    if stats.selected_devices.len() <= 1 {
        eprintln!(
            "[gpu-native] selected_gpu_device_id={} selected_gpu_device_name={} gpu_batch_files={} gpu_transfer_bytes={} gpu_streams={} gpu_double_buffered={} pinned_host_buffers={} gpu_batch_count={} gpu_overlap_batches={} gpu_pattern_count={} gpu_pattern_batches={} gpu_single_dispatch={} gpu_transfer_time_ms={:.3} gpu_kernel_time_ms={:.3} gpu_host_file_read_time_ms={:.3} gpu_host_preprocess_time_ms={:.3} gpu_host_to_pinned_copy_time_ms={:.3} gpu_cpu_staging_bytes={} gpu_pageable_host_staging_bytes={} gpu_transfer_throughput_gbps={:.2}",
            stats.selected_device.device_id,
            stats.selected_device.name,
            stats.searched_files,
            stats.transfer_bytes,
            stats.pipeline.stream_count,
            stats.pipeline.double_buffered,
            stats.pipeline.pinned_host_buffers,
            stats.pipeline.batch_count,
            stats.pipeline.overlapped_batches,
            stats.pipeline.pattern_count,
            stats.pipeline.pattern_batch_count,
            stats.pipeline.single_dispatch,
            stats.pipeline.transfer_time_ms,
            stats.pipeline.kernel_time_ms,
            stats.pipeline.host_file_read_time_ms,
            stats.pipeline.host_preprocess_time_ms,
            stats.pipeline.host_to_pinned_copy_time_ms,
            stats.pipeline.cpu_staging_bytes,
            stats.pipeline.pageable_host_staging_bytes,
            stats.pipeline.transfer_throughput_bytes_s / 1_000_000_000.0
        );
        return;
    }
    eprintln!(
        "[gpu-native] selected_gpu_device_ids={} selected_gpu_device_names={} gpu_batch_files={} gpu_transfer_bytes={} gpu_streams={} gpu_double_buffered={} pinned_host_buffers={} gpu_batch_count={} gpu_overlap_batches={} gpu_pattern_count={} gpu_pattern_batches={} gpu_single_dispatch={} gpu_transfer_time_ms={:.3} gpu_kernel_time_ms={:.3} gpu_host_file_read_time_ms={:.3} gpu_host_preprocess_time_ms={:.3} gpu_host_to_pinned_copy_time_ms={:.3} gpu_cpu_staging_bytes={} gpu_pageable_host_staging_bytes={} gpu_transfer_throughput_gbps={:.2}",
        stats.selected_devices.iter().map(|d| d.device_id.to_string()).collect::<Vec<_>>().join(","),
        stats.selected_devices.iter().map(|d| d.name.as_str()).collect::<Vec<_>>().join(" | "),
        stats.searched_files,
        stats.transfer_bytes,
        stats.pipeline.stream_count,
        stats.pipeline.double_buffered,
        stats.pipeline.pinned_host_buffers,
        stats.pipeline.batch_count,
        stats.pipeline.overlapped_batches,
        stats.pipeline.pattern_count,
        stats.pipeline.pattern_batch_count,
        stats.pipeline.single_dispatch,
        stats.pipeline.transfer_time_ms,
        stats.pipeline.kernel_time_ms,
        stats.pipeline.host_file_read_time_ms,
        stats.pipeline.host_preprocess_time_ms,
        stats.pipeline.host_to_pinned_copy_time_ms,
        stats.pipeline.cpu_staging_bytes,
        stats.pipeline.pageable_host_staging_bytes,
        stats.pipeline.transfer_throughput_bytes_s / 1_000_000_000.0
    );

    for device_stats in &stats.device_stats {
        eprintln!(
            "[gpu-native] gpu_device_id={} gpu_device_name={} gpu_device_files={} gpu_device_matches={} gpu_device_transfer_bytes={} gpu_device_streams={} gpu_device_batch_count={} gpu_device_transfer_time_ms={:.3} gpu_device_kernel_time_ms={:.3} gpu_device_host_file_read_time_ms={:.3} gpu_device_host_preprocess_time_ms={:.3} gpu_device_host_to_pinned_copy_time_ms={:.3} gpu_device_cpu_staging_bytes={} gpu_device_pageable_host_staging_bytes={} gpu_device_transfer_throughput_gbps={:.2}",
            device_stats.device.device_id,
            device_stats.device.name,
            device_stats.searched_files,
            device_stats.total_matches,
            device_stats.transfer_bytes,
            device_stats.pipeline.stream_count,
            device_stats.pipeline.batch_count,
            device_stats.pipeline.transfer_time_ms,
            device_stats.pipeline.kernel_time_ms,
            device_stats.pipeline.host_file_read_time_ms,
            device_stats.pipeline.host_preprocess_time_ms,
            device_stats.pipeline.host_to_pinned_copy_time_ms,
            device_stats.pipeline.cpu_staging_bytes,
            device_stats.pipeline.pageable_host_staging_bytes,
            device_stats.pipeline.transfer_throughput_bytes_s / 1_000_000_000.0
        );
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn build_ndjson_search_lines(
    decision: RoutingDecision,
    pattern: &str,
    path: &str,
    requested_gpu_device_ids: &[i32],
    routing_gpu_device_ids: &[i32],
    matches: Vec<SearchMatchJson>,
    result_incomplete: Option<bool>,
    incomplete_reason_class: Option<String>,
    incomplete_paths_count: Option<usize>,
    incomplete_reason: Option<String>,
    path_was_defaulted: Option<bool>,
    scope_note: Option<&'static str>,
    binary_match_files: Option<usize>,
    include_summary_routing: bool,
    fallback_reason: Option<String>,
    explicit_total_matches: Option<usize>,
) -> anyhow::Result<Vec<String>> {
    let total_matches =
        explicit_total_matches.unwrap_or_else(|| distinct_non_context_match_count(&matches));
    let mut lines = Vec::with_capacity(matches.len() + 1);
    for matched in matches {
        let proof_fields = gpu_proof_fields(
            requested_gpu_device_ids,
            decision.routing_backend(),
            decision.sidecar_used(),
        );
        let payload = SearchMatchNdjson {
            version: JSON_OUTPUT_VERSION,
            routing_backend: decision.routing_backend(),
            routing_reason: decision.reason,
            sidecar_used: decision.sidecar_used(),
            requested_gpu_device_ids: requested_gpu_device_ids.to_vec(),
            routing_gpu_device_ids: routing_gpu_device_ids.to_vec(),
            gpu_evidence_status: proof_fields.gpu_evidence_status,
            gpu_proof: proof_fields.gpu_proof,
            native_gpu_unavailable: proof_fields.native_gpu_unavailable,
            not_gpu_proof_reason: proof_fields.not_gpu_proof_reason,
            query: pattern,
            path,
            file: &matched.file,
            line: matched.line,
            // Reuse the fields the producer already computed (via `native_json_text_fields` or
            // `guaranteed_utf8_match_fields`) -- no need to re-derive from `matched.raw` here.
            text: matched.text.as_deref(),
            bytes: matched.bytes.clone(),
            pattern_id: matched.pattern_id,
            pattern_text: matched.pattern_text.as_deref(),
            kind: matched.kind,
        };
        lines.push(serde_json::to_string(&payload)?);
    }

    let emit_summary_routing = include_summary_routing || binary_match_files.is_some();
    let summary_proof_fields = emit_summary_routing.then(|| {
        gpu_proof_fields(
            requested_gpu_device_ids,
            decision.routing_backend(),
            decision.sidecar_used(),
        )
    });
    lines.push(serde_json::to_string(&SearchSummaryNdjson {
        record_type: "summary",
        version: JSON_OUTPUT_VERSION,
        total_matches,
        routing_backend: emit_summary_routing.then(|| decision.routing_backend()),
        routing_reason: emit_summary_routing.then_some(decision.reason),
        sidecar_used: emit_summary_routing.then_some(decision.sidecar_used()),
        requested_gpu_device_ids: emit_summary_routing.then(|| requested_gpu_device_ids.to_vec()),
        routing_gpu_device_ids: emit_summary_routing.then(|| routing_gpu_device_ids.to_vec()),
        gpu_evidence_status: summary_proof_fields
            .as_ref()
            .and_then(|fields| fields.gpu_evidence_status),
        gpu_proof: summary_proof_fields
            .as_ref()
            .and_then(|fields| fields.gpu_proof),
        native_gpu_unavailable: summary_proof_fields
            .as_ref()
            .and_then(|fields| fields.native_gpu_unavailable),
        not_gpu_proof_reason: summary_proof_fields.and_then(|fields| fields.not_gpu_proof_reason),
        result_incomplete,
        incomplete_reason_class,
        incomplete_paths_count,
        incomplete_reason,
        path_was_defaulted,
        scope_note,
        binary_match_files,
        fallback_reason,
    })?);

    Ok(lines)
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_ndjson_search_lines(
    decision: RoutingDecision,
    pattern: &str,
    path: &str,
    requested_gpu_device_ids: &[i32],
    routing_gpu_device_ids: &[i32],
    matches: Vec<SearchMatchJson>,
    incomplete_paths: Option<usize>,
    scope_fields: (Option<bool>, Option<&'static str>),
    binary_match_files: Option<usize>,
) -> anyhow::Result<Vec<String>> {
    let (result_incomplete, incomplete_reason_class, incomplete_paths_count) =
        incomplete_envelope_fields(incomplete_paths);
    let total_matches = distinct_non_context_match_count(&matches);
    let (path_was_defaulted, scope_note) = scope_fields;
    let include_summary_routing =
        !requested_gpu_device_ids.is_empty() || !routing_gpu_device_ids.is_empty();
    build_ndjson_search_lines(
        decision,
        pattern,
        path,
        requested_gpu_device_ids,
        routing_gpu_device_ids,
        matches,
        result_incomplete,
        incomplete_reason_class.map(str::to_string),
        incomplete_paths_count,
        None,
        path_was_defaulted,
        scope_note,
        binary_match_files,
        include_summary_routing,
        None,
        Some(total_matches),
    )
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn emit_ndjson_search_results(
    decision: RoutingDecision,
    pattern: &str,
    path: &str,
    requested_gpu_device_ids: &[i32],
    routing_gpu_device_ids: &[i32],
    matches: Vec<SearchMatchJson>,
    incomplete_paths: Option<usize>,
    path_was_implicit: bool,
    binary_match_files: Option<usize>,
) -> anyhow::Result<()> {
    let total_matches = distinct_non_context_match_count(&matches);
    let scope_fields = defaulted_scope_fields(
        path_was_implicit,
        total_matches.saturating_add(binary_match_files.unwrap_or_default()),
    );
    let lines = render_ndjson_search_lines(
        decision,
        pattern,
        path,
        requested_gpu_device_ids,
        routing_gpu_device_ids,
        matches,
        incomplete_paths,
        scope_fields,
        binary_match_files,
    )?;
    for line in lines {
        println!("{line}");
    }

    Ok(())
}

fn validated_routed_gpu_device_ids(ids: &[u32]) -> anyhow::Result<Vec<i32>> {
    ids.iter()
        .copied()
        .map(|id| {
            i32::try_from(id).map_err(|_| {
                anyhow::anyhow!(
                    "GPU sidecar returned out-of-range routed GPU device ID {id} (max {})",
                    i32::MAX
                )
            })
        })
        .collect()
}

pub(crate) fn render_gpu_sidecar_ndjson_lines(
    decision: RoutingDecision,
    pattern: &str,
    path: &str,
    requested_gpu_device_ids: &[i32],
    stdout: &str,
    path_was_implicit: bool,
    force_incomplete: bool,
) -> anyhow::Result<(Vec<String>, bool)> {
    let (lines, is_incomplete, _total_matches) = render_gpu_sidecar_ndjson_lines_with_total(
        decision,
        pattern,
        path,
        requested_gpu_device_ids,
        stdout,
        path_was_implicit,
        force_incomplete,
    )?;
    Ok((lines, is_incomplete))
}

fn render_gpu_sidecar_ndjson_lines_with_total(
    decision: RoutingDecision,
    pattern: &str,
    path: &str,
    requested_gpu_device_ids: &[i32],
    stdout: &str,
    path_was_implicit: bool,
    force_incomplete: bool,
) -> anyhow::Result<(Vec<String>, bool, usize)> {
    let payload = parse_gpu_sidecar_search_payload(stdout)?;
    let total_matches = payload.total_matches;
    let is_incomplete = payload.result_incomplete == Some(true) || force_incomplete;
    let result_incomplete = is_incomplete.then_some(true);
    let incomplete_reason_class = is_incomplete
        .then_some(payload.incomplete_reason_class)
        .flatten();
    let incomplete_reason = is_incomplete.then_some(payload.incomplete_reason).flatten();
    let fallback_reason = payload
        .fallback_reason
        .filter(|reason| !reason.trim().is_empty());
    let routing_gpu_device_ids = validated_routed_gpu_device_ids(&payload.routing_gpu_device_ids)?;
    // EXEMPT from the raw-bytes/base64-fallback treatment (task #266): `entry`
    // was JSON-deserialized from the Python sidecar's own stdout, which is
    // itself a UTF-8-only wire format -- a non-UTF-8 byte could never have
    // survived the sidecar's own JSON encoding to reach this point.
    let matches: Vec<SearchMatchJson> = payload
        .matches
        .into_iter()
        .map(|entry| {
            let (text, bytes, raw) = guaranteed_utf8_match_fields(entry.text);
            SearchMatchJson {
                file: entry.file,
                line: entry.line_number,
                text,
                bytes,
                raw,
                range: None,
                meta_variables: None,
                pattern_id: entry.pattern_id,
                pattern_text: entry.pattern_text,
                kind: None,
            }
        })
        .collect();
    let (path_was_defaulted, scope_note) = defaulted_scope_fields(path_was_implicit, total_matches);
    let lines = build_ndjson_search_lines(
        decision,
        pattern,
        path,
        requested_gpu_device_ids,
        &routing_gpu_device_ids,
        matches,
        result_incomplete,
        incomplete_reason_class,
        None,
        incomplete_reason,
        path_was_defaulted,
        scope_note,
        None,
        true,
        fallback_reason,
        Some(total_matches),
    )?;
    Ok((lines, is_incomplete, total_matches))
}

pub(crate) fn format_gpu_sidecar_structured_output(
    params: &GpuSearchParams<'_>,
    stdout: &str,
    exit_code: i32,
) -> anyhow::Result<(String, i32)> {
    if (exit_code == 0 || exit_code == 1 || exit_code == 2) && !stdout.trim().is_empty() {
        if params.ndjson {
            let (lines, is_incomplete, total_matches) = render_gpu_sidecar_ndjson_lines_with_total(
                RoutingDecision::gpu_sidecar(),
                params.query,
                params.path,
                params.gpu_device_ids,
                stdout,
                params.path_was_implicit,
                exit_code == 2,
            )?;
            let formatted = format!("{}\n", lines.join("\n"));
            let effective_exit = if is_incomplete || exit_code == 2 {
                2
            } else if total_matches > 0 {
                0
            } else {
                1
            };
            return Ok((formatted, effective_exit));
        }
        if params.json {
            let mut normalized = normalize_gpu_sidecar_json(
                stdout,
                params.gpu_device_ids,
                params.path_was_implicit,
            )?;
            if exit_code == 2
                && normalized.get("result_incomplete") != Some(&serde_json::Value::Bool(true))
            {
                normalized["result_incomplete"] = serde_json::json!(true);
            }
            let total_matches = normalized
                .get("total_matches")
                .and_then(|value| value.as_u64())
                .unwrap_or(0);
            let effective_exit = if normalized.get("result_incomplete")
                == Some(&serde_json::Value::Bool(true))
                || exit_code == 2
            {
                2
            } else if total_matches > 0 {
                0
            } else {
                1
            };
            return Ok((
                format!("{}\n", serde_json::to_string_pretty(&normalized)?),
                effective_exit,
            ));
        }
    }
    Ok((stdout.to_string(), exit_code))
}

pub(crate) fn parse_gpu_sidecar_search_payload(
    stdout: &str,
) -> anyhow::Result<GpuSidecarSearchPayload> {
    serde_json::from_str(stdout).map_err(|err| {
        anyhow::anyhow!(
            "GPU sidecar returned malformed search JSON payload: expected {{total_matches, total_files, matches[]}} with string file/text fields and integer line_number values ({err})"
        )
    })
}

/// Hand-built sidecar envelope; keep it aligned with the derived emitters in all builds.
pub(crate) fn normalize_gpu_sidecar_json(
    stdout: &str,
    requested_gpu_device_ids: &[i32],
    path_was_implicit: bool,
) -> anyhow::Result<serde_json::Value> {
    let payload = parse_gpu_sidecar_search_payload(stdout)?;
    let routing_gpu_device_ids = validated_routed_gpu_device_ids(&payload.routing_gpu_device_ids)?;
    let proof_fields = gpu_proof_fields(
        requested_gpu_device_ids,
        RoutingDecision::gpu_sidecar().routing_backend(),
        RoutingDecision::gpu_sidecar().sidecar_used(),
    );
    let requested_gpu_device_ids = requested_gpu_device_ids
        .iter()
        .copied()
        .filter(|device_id| *device_id >= 0)
        .map(|device_id| device_id as u32)
        .collect::<Vec<_>>();

    let normalized_matches = payload
        .matches
        .into_iter()
        .map(|entry| {
            let mut value = serde_json::json!({
                "file": entry.file,
                "line_number": entry.line_number,
                "text": entry.text,
            });
            if let Some(pattern_id) = entry.pattern_id {
                value["pattern_id"] = serde_json::json!(pattern_id);
            }
            if let Some(pattern_text) = entry.pattern_text {
                value["pattern_text"] = serde_json::json!(pattern_text);
            }
            value
        })
        .collect::<Vec<_>>();

    let mut value = serde_json::json!({
        "version": JSON_OUTPUT_VERSION,
        "routing_backend": RoutingDecision::gpu_sidecar().routing_backend(),
        "routing_reason": RoutingDecision::gpu_sidecar().reason,
        "sidecar_used": RoutingDecision::gpu_sidecar().sidecar_used(),
        "total_matches": payload.total_matches,
        "total_files": payload.total_files,
        "requested_gpu_device_ids": requested_gpu_device_ids,
        "routing_gpu_device_ids": routing_gpu_device_ids,
        "matches": normalized_matches,
    });
    if let Some(gpu_evidence_status) = proof_fields.gpu_evidence_status {
        value["gpu_evidence_status"] = serde_json::json!(gpu_evidence_status);
    }
    if let Some(gpu_proof) = proof_fields.gpu_proof {
        value["gpu_proof"] = serde_json::json!(gpu_proof);
    }
    if let Some(native_gpu_unavailable) = proof_fields.native_gpu_unavailable {
        value["native_gpu_unavailable"] = serde_json::json!(native_gpu_unavailable);
    }
    if let Some(not_gpu_proof_reason) = proof_fields.not_gpu_proof_reason {
        value["not_gpu_proof_reason"] = serde_json::json!(not_gpu_proof_reason);
    }
    if let Some(fallback_reason) = payload
        .fallback_reason
        .filter(|reason| !reason.trim().is_empty())
    {
        value["fallback_reason"] = serde_json::json!(fallback_reason);
    }
    if payload.result_incomplete == Some(true) {
        value["result_incomplete"] = serde_json::json!(true);
        if let Some(reason_class) = payload.incomplete_reason_class {
            value["incomplete_reason_class"] = serde_json::json!(reason_class);
        }
        if let Some(reason) = payload.incomplete_reason {
            value["incomplete_reason"] = serde_json::json!(reason);
        }
    }
    // Task #26. Same shared gate as every sibling envelope, so this route cannot drift from them
    // -- which is exactly what it had already done by being invisible to a derive-macro census.
    // Insert-when-applicable mirrors the siblings' `skip_serializing_if`: an explicitly-scoped
    // search adds neither key and stays byte-identical for existing consumers.
    let (path_was_defaulted, scope_note) =
        defaulted_scope_fields(path_was_implicit, payload.total_matches);
    if let Some(path_was_defaulted) = path_was_defaulted {
        value["path_was_defaulted"] = serde_json::json!(path_was_defaulted);
    }
    if let Some(scope_note) = scope_note {
        value["scope_note"] = serde_json::json!(scope_note);
    }
    Ok(value)
}

pub(crate) fn emit_verbose_metadata(decision: RoutingDecision) {
    eprintln!(
        "[routing] routing_backend={} routing_reason={} sidecar_used={}",
        decision.routing_backend(),
        decision.reason,
        decision.sidecar_used()
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn should_emit_with_filename_honors_force_flag_for_single_matching_file() {
        let single_match = vec![SearchMatchJson {
            file: "file1.txt".to_string(),
            line: 1,
            text: Some("alpha".to_string()),
            bytes: None,
            raw: b"alpha".to_vec(),
            range: None,
            meta_variables: None,
            pattern_id: None,
            pattern_text: None,
            kind: None,
        }];
        assert!(!should_emit_with_filename(
            "file1.txt",
            &single_match,
            false
        ));
        assert!(should_emit_with_filename(
            "file1.txt file2.txt",
            &single_match,
            true
        ));
    }

    #[test]
    fn normalize_gpu_sidecar_json_preserves_incomplete_fields_and_omits_when_complete() {
        let incomplete_stdout = serde_json::json!({
            "total_matches": 1,
            "total_files": 1,
            "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
            "routing_gpu_device_ids": [0],
            "result_incomplete": true,
            "incomplete_reason_class": "scan_limit",
            "incomplete_reason": "directory scan exceeded 10 files",
        })
        .to_string();

        let normalized = normalize_gpu_sidecar_json(&incomplete_stdout, &[0], false)
            .expect("incomplete sidecar json must normalize");
        assert_eq!(normalized["result_incomplete"], serde_json::json!(true));
        assert_eq!(
            normalized["incomplete_reason_class"],
            serde_json::json!("scan_limit")
        );
        assert_eq!(
            normalized["incomplete_reason"],
            serde_json::json!("directory scan exceeded 10 files")
        );

        let complete_stdout = serde_json::json!({
            "total_matches": 1,
            "total_files": 1,
            "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
            "routing_gpu_device_ids": [0],
        })
        .to_string();
        let complete = normalize_gpu_sidecar_json(&complete_stdout, &[0], false)
            .expect("complete sidecar json must normalize");
        assert!(complete.get("result_incomplete").is_none());
        assert!(complete.get("incomplete_reason_class").is_none());
        assert!(complete.get("incomplete_reason").is_none());
    }

    #[test]
    fn render_gpu_sidecar_ndjson_lines_emits_incomplete_summary_without_matches_array() {
        let incomplete_stdout = serde_json::json!({
            "total_matches": 1,
            "total_files": 1,
            "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
            "routing_gpu_device_ids": [0],
            "result_incomplete": true,
            "incomplete_reason_class": "scan_limit",
            "incomplete_reason": "directory scan exceeded 10 files",
        })
        .to_string();

        let (lines, is_incomplete) = render_gpu_sidecar_ndjson_lines(
            RoutingDecision::gpu_sidecar(),
            "ERROR",
            ".",
            &[0],
            &incomplete_stdout,
            false,
            true,
        )
        .expect("incomplete sidecar ndjson must render");
        assert!(is_incomplete);
        assert_eq!(lines.len(), 2);

        let match_line: serde_json::Value = serde_json::from_str(&lines[0]).unwrap();
        assert!(match_line.get("matches").is_none());
        assert_eq!(match_line["file"], "a.log");
        assert_eq!(match_line["line"], 3);
        assert_eq!(match_line["text"], "ERROR hit");
        assert_eq!(match_line["routing_gpu_device_ids"], serde_json::json!([0]));

        let summary_line: serde_json::Value = serde_json::from_str(&lines[1]).unwrap();
        assert_eq!(summary_line["type"], "summary");
        assert_eq!(summary_line["total_matches"], 1);
        assert_eq!(summary_line["result_incomplete"], true);
        assert_eq!(summary_line["incomplete_reason_class"], "scan_limit");
        assert_eq!(
            summary_line["incomplete_reason"],
            "directory scan exceeded 10 files"
        );
    }

    #[test]
    fn render_gpu_sidecar_ndjson_lines_zero_match_exit2_emits_routing_and_proof_fields() {
        let zero_match_stdout = serde_json::json!({
            "total_matches": 0,
            "total_files": 0,
            "matches": [],
            "routing_gpu_device_ids": [0],
            "result_incomplete": true,
            "incomplete_reason_class": "scan_limit",
            "incomplete_reason": "directory scan exceeded 10 files",
        })
        .to_string();

        let (lines, is_incomplete) = render_gpu_sidecar_ndjson_lines(
            RoutingDecision::gpu_sidecar(),
            "ERROR",
            ".",
            &[0],
            &zero_match_stdout,
            false,
            true,
        )
        .expect("zero-match incomplete sidecar ndjson must render");
        assert!(is_incomplete);
        assert_eq!(lines.len(), 1);

        let summary_line: serde_json::Value = serde_json::from_str(&lines[0]).unwrap();
        assert_eq!(summary_line["type"], "summary");
        assert_eq!(summary_line["total_matches"], 0);
        assert_eq!(
            summary_line["routing_backend"],
            RoutingDecision::gpu_sidecar().routing_backend()
        );
        assert_eq!(
            summary_line["routing_reason"],
            RoutingDecision::gpu_sidecar().reason
        );
        assert_eq!(summary_line["sidecar_used"], true);
        assert_eq!(
            summary_line["requested_gpu_device_ids"],
            serde_json::json!([0])
        );
        assert_eq!(
            summary_line["routing_gpu_device_ids"],
            serde_json::json!([0])
        );
        assert_eq!(summary_line["gpu_evidence_status"], "unsupported");
        assert_eq!(summary_line["gpu_proof"], false);
        assert_eq!(summary_line["native_gpu_unavailable"], true);
        assert!(summary_line["not_gpu_proof_reason"].is_string());
        assert_eq!(summary_line["result_incomplete"], true);
        assert_eq!(summary_line["incomplete_reason_class"], "scan_limit");
        assert_eq!(
            summary_line["incomplete_reason"],
            "directory scan exceeded 10 files"
        );
    }

    #[test]
    fn gpu_sidecar_output_rejects_out_of_range_routed_device_ids_in_json_and_ndjson() {
        let out_of_range_stdout = serde_json::json!({
            "total_matches": 1,
            "total_files": 1,
            "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
            "routing_gpu_device_ids": [2_147_483_648_u64],
        })
        .to_string();

        assert!(
            render_gpu_sidecar_ndjson_lines(
                RoutingDecision::gpu_sidecar(),
                "ERROR",
                ".",
                &[0],
                &out_of_range_stdout,
                false,
                false,
            )
            .is_err(),
            "ndjson renderer must reject routed GPU device IDs > i32::MAX"
        );
        assert!(
            normalize_gpu_sidecar_json(&out_of_range_stdout, &[0], false).is_err(),
            "json normalizer must reject routed GPU device IDs > i32::MAX"
        );
    }

    #[test]
    fn format_gpu_sidecar_structured_output_maps_three_way_exit_and_propagates_fallback_reason() {
        let patterns = vec!["ERROR".to_string()];
        let make_params = |json: bool, ndjson: bool| GpuSearchParams {
            patterns: &patterns,
            query: "ERROR",
            path: ".",
            line_number: true,
            ignore_case: false,
            smart_case: false,
            fixed_strings: false,
            invert_match: false,
            count: false,
            context: None,
            before_context: None,
            after_context: None,
            max_count: None,
            word_regexp: false,
            globs: Vec::new(),
            hidden: false,
            max_depth: None,
            text: false,
            no_ignore: false,
            gpu_device_ids: &[0],
            json,
            ndjson,
            verbose: false,
            replace: None,
            only_matching: false,
            max_filesize: None,
            color: None,
            no_ignore_vcs: false,
            path_was_implicit: false,
        };

        let no_match_stdout = serde_json::json!({
            "total_matches": 0,
            "total_files": 0,
            "matches": [],
            "routing_gpu_device_ids": [],
            "fallback_reason": "torch_regex_cpu_fallback",
        })
        .to_string();

        for sidecar_exit in [0, 1] {
            let (json_out, json_exit) = format_gpu_sidecar_structured_output(
                &make_params(true, false),
                &no_match_stdout,
                sidecar_exit,
            )
            .expect("zero-match json must format");
            assert_eq!(json_exit, 1);
            let parsed: serde_json::Value = serde_json::from_str(&json_out).unwrap();
            assert_eq!(parsed["total_matches"], 0);
            assert_eq!(parsed["gpu_proof"], false);
            assert_eq!(parsed["fallback_reason"], "torch_regex_cpu_fallback");

            let (ndjson_out, ndjson_exit) = format_gpu_sidecar_structured_output(
                &make_params(false, true),
                &no_match_stdout,
                sidecar_exit,
            )
            .expect("zero-match ndjson must format");
            assert_eq!(ndjson_exit, 1);
            let lines: Vec<&str> = ndjson_out.lines().collect();
            assert_eq!(lines.len(), 1);
            let summary: serde_json::Value = serde_json::from_str(lines[0]).unwrap();
            assert_eq!(summary["type"], "summary");
            assert_eq!(summary["total_matches"], 0);
            assert_eq!(summary["gpu_proof"], false);
            assert_eq!(summary["fallback_reason"], "torch_regex_cpu_fallback");
        }

        let hit_stdout = serde_json::json!({
            "total_matches": 1,
            "total_files": 1,
            "matches": [{"file": "a.log", "line_number": 1, "text": "ERROR hit"}],
            "routing_gpu_device_ids": [],
            "fallback_reason": "torch_regex_cpu_fallback",
        })
        .to_string();
        let (hit_json_out, hit_exit) =
            format_gpu_sidecar_structured_output(&make_params(true, false), &hit_stdout, 0)
                .expect("hit json must format");
        assert_eq!(hit_exit, 0);
        let parsed_hit: serde_json::Value = serde_json::from_str(&hit_json_out).unwrap();
        assert_eq!(parsed_hit["fallback_reason"], "torch_regex_cpu_fallback");
        assert_eq!(parsed_hit["gpu_proof"], false);

        let incomplete_stdout = serde_json::json!({
            "total_matches": 0,
            "total_files": 0,
            "matches": [],
            "routing_gpu_device_ids": [0],
            "result_incomplete": true,
            "incomplete_reason_class": "scan_limit",
            "incomplete_reason": "directory scan exceeded 10 files",
        })
        .to_string();
        let (_, incomplete_exit) =
            format_gpu_sidecar_structured_output(&make_params(true, false), &incomplete_stdout, 2)
                .expect("incomplete json must format");
        assert_eq!(incomplete_exit, 2);

        // Sidecar reports line-based total_matches=5 across 6 -o span entries: NDJSON summary
        // must preserve total_matches=5 rather than recounting span rows.
        let only_matching_stdout = serde_json::json!({
            "total_matches": 5,
            "total_files": 1,
            "matches": [
                {"file": "a.log", "line_number": 1, "text": "ERR"},
                {"file": "a.log", "line_number": 1, "text": "ERR"},
                {"file": "a.log", "line_number": 2, "text": "ERR"},
                {"file": "a.log", "line_number": 3, "text": "ERR"},
                {"file": "a.log", "line_number": 4, "text": "ERR"},
                {"file": "a.log", "line_number": 5, "text": "ERR"},
            ],
            "routing_gpu_device_ids": [0],
        })
        .to_string();
        let (om_ndjson_out, om_ndjson_exit) = format_gpu_sidecar_structured_output(
            &make_params(false, true),
            &only_matching_stdout,
            0,
        )
        .expect("only-matching ndjson must format");
        assert_eq!(om_ndjson_exit, 0);
        let om_lines: Vec<&str> = om_ndjson_out.lines().collect();
        assert_eq!(om_lines.len(), 7);
        let om_summary: serde_json::Value = serde_json::from_str(om_lines[6]).unwrap();
        assert_eq!(om_summary["type"], "summary");
        assert_eq!(om_summary["total_matches"], 5);
    }

    #[test]
    fn c6_21_ndjson_search_lines_include_routed_devices_and_zero_match_summary_routing() {
        let hit_lines = render_ndjson_search_lines(
            RoutingDecision::native_gpu_explicit(),
            "quickstart",
            "README.md",
            &[0],
            &[0],
            vec![SearchMatchJson {
                file: "README.md".to_string(),
                line: 21,
                text: Some("quickstart".to_string()),
                bytes: None,
                raw: b"quickstart".to_vec(),
                range: None,
                meta_variables: None,
                pattern_id: None,
                pattern_text: None,
                kind: None,
            }],
            Some(0),
            (None, None),
            None,
        )
        .expect("hit ndjson must render");
        assert_eq!(hit_lines.len(), 2);
        let hit_match: serde_json::Value = serde_json::from_str(&hit_lines[0]).unwrap();
        assert_eq!(hit_match["routing_gpu_device_ids"], serde_json::json!([0]));
        assert_eq!(hit_match["gpu_proof"], true);
        let hit_summary: serde_json::Value = serde_json::from_str(&hit_lines[1]).unwrap();
        assert_eq!(hit_summary["type"], "summary");
        assert_eq!(
            hit_summary["routing_gpu_device_ids"],
            serde_json::json!([0])
        );
        assert_eq!(hit_summary["gpu_proof"], true);

        let zero_lines = render_ndjson_search_lines(
            RoutingDecision::native_gpu_explicit(),
            "absent",
            "README.md",
            &[0],
            &[0],
            Vec::new(),
            Some(0),
            (None, None),
            None,
        )
        .expect("zero-match ndjson must render");
        assert_eq!(zero_lines.len(), 1);
        let zero_summary: serde_json::Value = serde_json::from_str(&zero_lines[0]).unwrap();
        assert_eq!(zero_summary["type"], "summary");
        assert_eq!(zero_summary["total_matches"], 0);
        assert_eq!(
            zero_summary["routing_backend"],
            RoutingDecision::native_gpu_explicit().routing_backend()
        );
        assert_eq!(
            zero_summary["routing_reason"],
            RoutingDecision::native_gpu_explicit().reason
        );
        assert_eq!(zero_summary["sidecar_used"], false);
        assert_eq!(
            zero_summary["requested_gpu_device_ids"],
            serde_json::json!([0])
        );
        assert_eq!(
            zero_summary["routing_gpu_device_ids"],
            serde_json::json!([0])
        );
        assert_eq!(zero_summary["gpu_proof"], true);
    }

    #[cfg(all(feature = "cuda", unix))]
    #[test]
    fn gpu_native_plain_and_count_do_not_merge_colliding_non_utf8_unix_paths() {
        use std::os::unix::ffi::OsStrExt;
        use tensor_grep_rs::gpu_native::{CudaDeviceInfo, GpuNativeSearchMatch};

        let path_a = PathBuf::from(OsStr::from_bytes(b"dir/\xfe.txt"));
        let path_b = PathBuf::from(OsStr::from_bytes(b"dir/\xff.txt"));
        assert_ne!(path_a, path_b);
        assert_eq!(path_a.to_string_lossy(), path_b.to_string_lossy());

        let stats = GpuNativeSearchStats {
            searched_files: 2,
            matched_files: 2,
            total_matches: 2,
            transfer_bytes: 16,
            pattern_count: 1,
            selected_device: CudaDeviceInfo {
                device_id: 0,
                name: "test".to_string(),
                compute_capability: (8, 0),
            },
            selected_devices: Vec::new(),
            device_stats: Vec::new(),
            matches: vec![
                GpuNativeSearchMatch {
                    path: path_a,
                    line_number: 1,
                    raw: b"needle".to_vec(),
                    pattern_id: 0,
                    pattern_text: "needle".to_string(),
                },
                GpuNativeSearchMatch {
                    path: path_b,
                    line_number: 1,
                    raw: b"needle".to_vec(),
                    pattern_id: 0,
                    pattern_text: "needle".to_string(),
                },
            ],
            pipeline: GpuPipelineStats::default(),
            walk_errors: 0,
        };

        let mut plain_buf = Vec::new();
        write_gpu_native_plain_results("nonexistent-single-path", &stats, true, &mut plain_buf)
            .expect("plain output must succeed");
        let plain_out = String::from_utf8(plain_buf).expect("display output must be valid UTF-8");
        let plain_lines: Vec<&str> = plain_out.lines().collect();
        assert_eq!(plain_lines.len(), 2);
        assert_eq!(plain_lines[0], "dir/\u{FFFD}.txt:1:needle");
        assert_eq!(plain_lines[1], "dir/\u{FFFD}.txt:1:needle");

        let mut count_buf = Vec::new();
        write_gpu_native_count_results("nonexistent-single-path", &stats, &mut count_buf)
            .expect("count output must succeed");
        let count_out = String::from_utf8(count_buf).expect("display output must be valid UTF-8");
        let count_lines: Vec<&str> = count_out.lines().collect();
        assert_eq!(count_lines.len(), 2);
        assert_eq!(count_lines[0], "dir/\u{FFFD}.txt:1");
        assert_eq!(count_lines[1], "dir/\u{FFFD}.txt:1");
    }
}
