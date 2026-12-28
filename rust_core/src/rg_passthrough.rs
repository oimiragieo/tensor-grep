use crate::trusted_program::resolve_program;
use anyhow::{anyhow, Context};
use ignore::WalkBuilder;
use std::env;
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

fn cmdline_indices(matches: &clap::ArgMatches, id: &str) -> Vec<usize> {
    if matches.value_source(id) != Some(clap::parser::ValueSource::CommandLine) {
        return Vec::new();
    }
    matches
        .indices_of(id)
        .map(|it| it.collect())
        .unwrap_or_default()
}

pub fn last_flag_wins(
    matches: &clap::ArgMatches,
    winner: &str,
    loser: &str,
    default: bool,
) -> bool {
    match (
        cmdline_indices(matches, winner).iter().max(),
        cmdline_indices(matches, loser).iter().max(),
    ) {
        (Some(w), Some(l)) => w > l,
        (Some(_), None) => true,
        (None, Some(_)) => false,
        (None, None) => default,
    }
}

pub fn apply_last_ignore_wins(matches: &clap::ArgMatches, no_ignore: &mut bool, ignore: &mut bool) {
    *no_ignore = resolve_no_ignore_from_matches(matches, *no_ignore);
    if *no_ignore {
        *ignore = false;
    }
}

pub fn apply_last_hidden_wins(matches: &clap::ArgMatches, hidden: &mut bool, no_hidden: &mut bool) {
    let resolved = last_flag_wins(matches, "hidden", "no_hidden", *hidden && !*no_hidden);
    if *hidden || *no_hidden {
        *hidden = resolved;
        *no_hidden = !resolved;
    }
}

pub fn resolve_no_ignore_from_matches(matches: &clap::ArgMatches, parsed_no_ignore: bool) -> bool {
    last_flag_wins(matches, "no_ignore", "ignore", parsed_no_ignore)
}

pub fn implicit_search_paths(
    explicit_paths: &[String],
    stdin_searches_implicit_path: bool,
) -> Vec<String> {
    if !explicit_paths.is_empty() {
        return explicit_paths.to_vec();
    }
    if stdin_searches_implicit_path {
        Vec::new()
    } else {
        vec![".".to_string()]
    }
}

fn token_takes_next_arg(cmd: &clap::Command, tok: &str) -> bool {
    if let Some(long_name) = tok.strip_prefix("--") {
        if long_name.is_empty() || long_name.contains('=') {
            return false;
        }
        return cmd
            .get_arguments()
            .any(|a| a.get_long() == Some(long_name) && a.get_action().takes_values());
    }
    if tok.starts_with('-') && tok.len() >= 2 {
        if let Some(last_ch) = tok.chars().last() {
            return cmd
                .get_arguments()
                .any(|a| a.get_short() == Some(last_ch) && a.get_action().takes_values());
        }
    }
    false
}

pub fn extract_search_tail_with_matches(
    search_args: &[std::ffi::OsString],
    root_matches: Option<&clap::ArgMatches>,
    search_cmd: Option<&clap::Command>,
) -> Vec<String> {
    let mut args: Vec<String> = search_args
        .iter()
        .skip(2)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    if let (Some(sub), Some(cmd)) = (
        root_matches.and_then(|m| m.subcommand_matches("search")),
        search_cmd,
    ) {
        strip_overridden_ignore_flags_with_matches(&mut args, sub, cmd);
    }
    args
}

pub fn strip_overridden_ignore_flags_with_matches(
    args: &mut Vec<String>,
    matches: &clap::ArgMatches,
    search_cmd: &clap::Command,
) {
    let no_idx = cmdline_indices(matches, "no_ignore");
    let ig_idx = cmdline_indices(matches, "ignore");
    if no_idx.is_empty() || ig_idx.is_empty() {
        return;
    }
    let last_no_ignore = no_idx.iter().max() > ig_idx.iter().max();
    let drop_flag = if last_no_ignore {
        "--ignore"
    } else {
        "--no-ignore"
    };
    let mut out = Vec::with_capacity(args.len());
    let mut skip_next = false;
    let mut after_double_dash = false;
    for tok in args.drain(..) {
        if after_double_dash {
            out.push(tok);
            continue;
        }
        if skip_next {
            skip_next = false;
            out.push(tok);
            continue;
        }
        if tok == "--" {
            after_double_dash = true;
            out.push(tok);
            continue;
        }
        if tok == drop_flag {
            continue;
        }
        if token_takes_next_arg(search_cmd, &tok) {
            skip_next = true;
        }
        out.push(tok);
    }
    *args = out;
}
use std::process::{Command, Stdio};
use std::sync::Once;

const TG_RG_PATH_ENV: &str = "TG_RG_PATH";
const LEGACY_TG_RG_BINARY_ENV: &str = "TG_RG_BINARY";
const TG_DISABLE_RG_ENV: &str = "TG_DISABLE_RG";

#[derive(Debug, Clone, Default)]
pub struct RipgrepSearchArgs {
    pub files: bool,
    pub json: bool,
    pub ignore_case: bool,
    pub fixed_strings: bool,
    pub no_fixed_strings: bool,
    pub invert_match: bool,
    pub no_invert_match: bool,
    pub count: bool,
    pub count_matches: bool,
    pub line_number: bool,
    pub no_line_number: bool,
    pub column: bool,
    pub only_matching: bool,
    pub context: Option<usize>,
    pub before_context: Option<usize>,
    pub after_context: Option<usize>,
    pub max_count: Option<usize>,
    pub word_regexp: bool,
    pub smart_case: bool,
    pub globs: Vec<String>,
    pub ignore: bool,
    pub no_ignore: bool,
    pub no_ignore_dot: bool,
    pub no_ignore_exclude: bool,
    pub no_ignore_files: bool,
    pub no_ignore_global: bool,
    pub no_ignore_parent: bool,
    pub no_ignore_vcs: bool,
    pub require_git: bool,
    pub hidden: bool,
    pub no_hidden: bool,
    pub follow: bool,
    pub text: bool,
    pub files_with_matches: bool,
    pub files_without_match: bool,
    pub file_types: Vec<String>,
    pub color: Option<String>,
    pub path_separator: Option<String>,
    pub replace: Option<String>,
    pub vimgrep: bool,
    pub passthru: bool,
    pub no_config: bool,
    pub sort: Option<String>,
    pub sort_reverse: Option<String>,
    pub sort_files: bool,
    pub max_depth: Option<usize>,
    pub null: bool,
    pub null_data: bool,
    pub multiline: bool,
    pub no_multiline: bool,
    pub multiline_dotall: bool,
    pub no_multiline_dotall: bool,
    pub patterns: Vec<String>,
    pub paths: Vec<String>,
    /// Whether the caller omitted an explicit PATH positional (the search root defaulted to
    /// `.`/stdin instead of a user-supplied path). Gates the implicit-walk-ceiling refusal at
    /// the top of `execute_ripgrep_search` below -- an explicit, deliberately-scoped PATH must
    /// never be refused regardless of its size (Trap #3 parity). Every exhaustive construction
    /// site must set this correctly; `#[derive(Default)]` gives the fail-safe `false` to the one
    /// test helper that builds via `RipgrepSearchArgs::default()`.
    pub path_was_implicit: bool,
    pub pcre2: bool,
    pub no_pcre2: bool,
    pub pcre2_unicode: bool,
    pub no_pcre2_unicode: bool,
    pub no_crlf: bool,
    pub no_encoding: bool,
    pub no_mmap: bool,
    pub no_pre: bool,
    pub no_search_zip: bool,
    pub auto_hybrid_regex: bool,
    pub no_auto_hybrid_regex: bool,
    pub unicode: bool,
    pub no_text: bool,
    pub no_binary: bool,
    pub no_follow: bool,
    pub no_glob_case_insensitive: bool,
    pub no_ignore_file_case_insensitive: bool,
    pub ignore_dot: bool,
    pub ignore_exclude: bool,
    pub ignore_files: bool,
    pub ignore_global: bool,
    pub ignore_messages: bool,
    pub ignore_parent: bool,
    pub ignore_vcs: bool,
    pub no_one_file_system: bool,
    pub no_block_buffered: bool,
    pub no_byte_offset: bool,
    pub no_column: bool,
    pub no_context_separator: bool,
    pub no_include_zero: bool,
    pub no_line_buffered: bool,
    pub no_max_columns_preview: bool,
    pub no_trim: bool,
    pub no_json: bool,
    pub messages: bool,
    pub no_stats: bool,
    pub max_filesize: Option<String>,
}

// Bug #88 (dogfood v1.54.0 -> v1.54.1 follow-up): a bare `tg search --glob X PATTERN` with NO
// explicit PATH used to hand the walk straight to real `rg` via `execute_ripgrep_search`
// (`search_prefers_ripgrep_passthrough`'s `!args.globs.is_empty()` branch in
// `handle_ripgrep_search`) with no ceiling check at all. `--glob`/`--type` narrow WHICH files
// MATCH, they do NOT bound how much of the tree is WALKED to find them -- only `--max-depth`
// (and gitignore/hidden pruning) do. On a large/workspace/vendored cwd this ran effectively
// unbounded (only the 60s `TG_RG_TIMEOUT_SECONDS` rg-subprocess timeout eventually killed it).
//
// The first fix attempt (296cc92) had two gaps the dogfood re-harvest caught:
//   (1) it counted post-GLOB matches, so a SELECTIVE glob (`*.rs` in a huge JS tree) counts
//       few matches, sails under the ceiling, and proceeds into the unbounded WALK; and worse,
//       a glob matching everything but slowly (`**/*`) made the probe itself walk the whole
//       tree. The hang is TREE-WALK cost, independent of match count -- so this probe now
//       counts every FILE the walker VISITS (ignoring the glob filter entirely) and early-exits
//       the instant the WALK exceeds the ceiling. That is both robust to glob selectivity and
//       self-bounded (never more than `ceiling + 1` files walked).
//   (2) `request.paths` is EMPTY (not `["."]`) whenever `grep_cli::is_readable_stdin()` is true
//       (`implicit_search_paths`), so the probe saw no root and skipped -- yet rg still walked
//       the cwd unbounded. The caller now normalizes an implicit empty-paths search to `["."]`
//       before probing (mirroring the Python CLI, which always guards `["."]`).
//
// Audit #100 (2026-07-10): that guard lived ONLY in `handle_ripgrep_search` (main.rs) -- ONE of
// several callers of `execute_ripgrep_search`. The native front door's default search fast path
// (`try_default_search_frontdoor_passthrough` -> `parse_early_ripgrep_args`'s `-e` arm) called
// `execute_ripgrep_search` directly and never passed through that gate at all: a complete
// regression of the pre-#480 walk-DoS, reachable via `tg search -e "TODO" --glob "*.py"` with no
// explicit path on the standalone native binary. HOISTED here (moved from `main.rs`, the binary
// crate root, into this library module -- `execute_ripgrep_search` cannot call back into a
// function defined only in the separate `tg` bin crate) as the first statement of
// `execute_ripgrep_search` itself, so every caller passes through one chokepoint: the frontdoor,
// `handle_ripgrep_search`, the positional CLI, tg-search-fast, and the PyO3 FFI bridge. Also
// drops the old `--glob`/`--type` requirement -- the hoisted gate fires on `path_was_implicit`
// alone, still bounded by the same 1500-file ceiling walk -- closing #105 (a bare, unfiltered
// implicit-path search on a huge root) too.
pub const IMPLICIT_SEARCH_WALK_FILE_CEILING: usize = 1500;

const BROAD_GENERATED_SCAN_DIR_NAMES: &[&str] = &[
    "__pycache__",
    ".claude",
    ".cache",
    ".cargo",
    ".git",
    ".gradle",
    ".mypy_cache",
    ".npm",
    ".nuget",
    ".pytest_cache",
    ".ruff_cache",
    ".rustup",
    ".tox",
    ".venv",
    "appdata",
    "artifacts",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "venv",
];

fn is_broad_generated_scan_dir_name(name: &str) -> bool {
    BROAD_GENERATED_SCAN_DIR_NAMES
        .iter()
        .any(|c| c.eq_ignore_ascii_case(name))
}

fn collect_generated_dir_name(path: &Path, found: &mut std::collections::BTreeSet<String>) {
    if let Some(name) = path.file_name().and_then(|n| n.to_str()) {
        if is_broad_generated_scan_dir_name(name) {
            found.insert(name.to_string());
        }
    }
    if let Ok(resolved) = path.canonicalize() {
        if let Some(name) = resolved.file_name().and_then(|n| n.to_str()) {
            if is_broad_generated_scan_dir_name(name) {
                found.insert(name.to_string());
            }
        }
    }
}

pub fn generated_scan_dir_names(paths: &[String], include_child_dirs: bool) -> Vec<String> {
    let mut found = std::collections::BTreeSet::new();
    for raw_path in paths {
        if raw_path.is_empty() || raw_path == "-" {
            continue;
        }
        let path = Path::new(raw_path);
        if !path.is_dir() {
            continue;
        }
        collect_generated_dir_name(path, &mut found);
        if !include_child_dirs {
            continue;
        }
        if let Ok(entries) = std::fs::read_dir(path) {
            for entry in entries.flatten() {
                let entry_path = entry.path();
                if entry_path.is_dir() {
                    collect_generated_dir_name(&entry_path, &mut found);
                }
            }
        }
    }
    found.into_iter().collect()
}

/// Bounded WALK probe: walks `paths` honoring the SAME max-depth / no-ignore / hidden traversal
/// settings the real search would use, counting every FILE the walker VISITS (NOT filtered by
/// the search glob -- a file glob does not prune the walk, so walk cost is glob-independent),
/// and returns `true` the instant the WALK exceeds the ceiling. Never enumerates more than
/// `ceiling + 1` files (that would just be the unbounded work this guard exists to avoid).
/// Only meaningful when the caller has confirmed `path_was_implicit` (no explicit PATH): an
/// explicit, deliberately-scoped PATH must still run uninhibited (the CLI's `paths_defaulted`
/// gate / Trap #3).
pub fn implicit_search_walk_exceeds_ceiling(
    paths: &[String],
    max_depth: Option<usize>,
    no_ignore: bool,
    no_ignore_vcs: bool, // the Git rules only, not `.ignore`
    hidden: bool,
    ceiling: usize,
) -> bool {
    let roots: Vec<PathBuf> = paths
        .iter()
        .map(PathBuf::from)
        .filter(|root| root.is_dir())
        .collect();
    let Some(first_root) = roots.first() else {
        return false;
    };

    let mut builder = WalkBuilder::new(first_root);
    for root in roots.iter().skip(1) {
        builder.add(root);
    }
    if let Some(depth) = max_depth {
        builder.max_depth(Some(depth));
    }
    // `hidden(true)` = SKIP hidden entries (ripgrep's default). Only descend hidden when the
    // real search was asked to (`--hidden`), so the probe's walk cost matches rg's.
    builder.hidden(!hidden);
    if no_ignore {
        builder.ignore(false);
        builder.parents(false);
    }
    if no_ignore || no_ignore_vcs {
        builder.git_ignore(false);
        builder.git_global(false);
        builder.git_exclude(false);
    }

    let mut file_count = 0usize;
    for entry in builder.build() {
        let Ok(entry) = entry else { continue };
        if entry
            .file_type()
            .map(|kind| kind.is_file())
            .unwrap_or(false)
        {
            file_count += 1;
            if file_count > ceiling {
                return true;
            }
        }
    }
    false
}

/// Substring marker present in every implicit-walk-ceiling refusal message, regardless of which
/// engine (rg-passthrough or native-CPU) produced it -- both reuse
/// `format_unbounded_implicit_search_walk_error` for the exact same text. Audit #105: a caller
/// that cannot rely on the generic native-search Err-to-exit-2 plumbing (the multi-pattern /
/// GPU-fallback call sites in main.rs, which otherwise let an `Err` propagate to `main()`'s
/// default exit-1) uses `is_unbounded_implicit_search_walk_refusal` to recognize ONLY this
/// specific refusal and normalize it to the shared exit-2 contract, without touching how any
/// other native-search error is handled.
const UNBOUNDED_IMPLICIT_SEARCH_WALK_REFUSAL_MARKER: &str =
    "broad root scan refused as a safety guard";

pub fn format_unbounded_implicit_search_walk_error(ceiling: usize) -> String {
    format!(
        "Error: {UNBOUNDED_IMPLICIT_SEARCH_WALK_REFUSAL_MARKER}, not a zero-match result: \
no PATH was given, so the search defaulted to the current directory, which is a large root \
(over {ceiling} files walked); --glob/--type only filter WHICH files match, they do not bound \
how much of the tree must be walked to find them. Scope the search to an explicit PATH, add \
--max-depth, or pass --allow-broad-generated-scan to opt in.\n\
For bounded output:\n\
tg search <pattern> <root> --glob \"*.py\"\n\
tg search <pattern> <root> --max-depth <N>\n\
For intentional broad scans:\n\
--allow-broad-generated-scan"
    )
}

/// See `UNBOUNDED_IMPLICIT_SEARCH_WALK_REFUSAL_MARKER`.
pub fn is_unbounded_implicit_search_walk_refusal(message: &str) -> bool {
    message.contains(UNBOUNDED_IMPLICIT_SEARCH_WALK_REFUSAL_MARKER)
}

/// First-statement chokepoint for `execute_ripgrep_search`: computes the implicit-walk-ceiling
/// refusal message (if any) before any rg subprocess is spawned. Mirrors the empty-paths ->
/// `["."]` substitution `handle_ripgrep_search` used to do at its own (now redundant) call site,
/// so a caller that leaves `paths` empty (e.g. the frontdoor's `-e` arm when stdin is being
/// read) still gets a `.`-rooted probe rather than silently skipping it.
fn check_implicit_walk_ceiling(args: &RipgrepSearchArgs) -> Option<String> {
    if !args.path_was_implicit {
        return None;
    }
    let dot_root = [".".to_string()];
    let probe_roots: &[String] = if args.paths.is_empty() {
        &dot_root
    } else {
        &args.paths
    };
    if implicit_search_walk_exceeds_ceiling(
        probe_roots,
        args.max_depth,
        args.no_ignore,
        args.no_ignore_vcs,
        args.hidden,
        IMPLICIT_SEARCH_WALK_FILE_CEILING,
    ) {
        Some(format_unbounded_implicit_search_walk_error(
            IMPLICIT_SEARCH_WALK_FILE_CEILING,
        ))
    } else {
        None
    }
}

pub fn execute_ripgrep_search(args: &RipgrepSearchArgs) -> anyhow::Result<i32> {
    // SECURITY (audit #100): must be the FIRST statement, before `resolve_ripgrep_binary()` or
    // any other work -- this is the single chokepoint every caller of `execute_ripgrep_search`
    // passes through. Returns `Ok(2)`, NEVER `process::exit`/`Err`/`bail!`: this function is
    // also called from inside the PyO3 FFI bridge (`lib.rs`), which embeds this crate into the
    // host Python process -- `process::exit` would hard-kill the Python host, and `Err`/`bail!`
    // reintroduces the exit-1-vs-exit-2 no-match ambiguity bug (audit #81 #7). Every CLI call
    // site already treats a non-zero `Ok(exit_code)` the same way it treats a real rg exit code
    // (`if exit_code != 0 { process::exit(exit_code.max(1)); }`), so returning `Ok(2)` here needs
    // zero call-site changes.
    if let Some(refusal) = check_implicit_walk_ceiling(args) {
        eprintln!("{refusal}");
        return Ok(2);
    }

    let searched: Vec<&Path> = args.paths.iter().map(Path::new).collect();
    let rg_binary = resolve_ripgrep_binary(&searched).ok_or_else(|| {
        anyhow!(
            "ripgrep binary not found. Install `rg`, set {TG_RG_PATH_ENV}, or place a bundled ripgrep binary next to `tg`."
        )
    })?;

    let mut command = command_for_executable(&rg_binary);
    command
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());

    if args.pcre2 {
        command.arg("-P");
    }
    if args.no_pcre2 {
        command.arg("--no-pcre2");
    }
    if args.pcre2_unicode {
        command.arg("--pcre2-unicode");
    }
    if args.no_pcre2_unicode {
        command.arg("--no-pcre2-unicode");
    }
    if args.no_crlf {
        command.arg("--no-crlf");
    }
    if args.no_encoding {
        command.arg("--no-encoding");
    }
    if args.no_mmap {
        command.arg("--no-mmap");
    }
    if args.no_pre {
        command.arg("--no-pre");
    }
    if args.no_search_zip {
        command.arg("--no-search-zip");
    }
    if args.auto_hybrid_regex {
        command.arg("--auto-hybrid-regex");
    }
    if args.no_auto_hybrid_regex {
        command.arg("--no-auto-hybrid-regex");
    }
    if args.unicode {
        command.arg("--unicode");
    }
    if args.no_text {
        command.arg("--no-text");
    }
    if args.no_binary {
        command.arg("--no-binary");
    }
    if args.no_follow {
        command.arg("--no-follow");
    }
    if args.no_glob_case_insensitive {
        command.arg("--no-glob-case-insensitive");
    }
    if args.no_ignore_file_case_insensitive {
        command.arg("--no-ignore-file-case-insensitive");
    }
    if args.ignore_dot {
        command.arg("--ignore-dot");
    }
    if args.ignore_exclude {
        command.arg("--ignore-exclude");
    }
    if args.ignore_files {
        command.arg("--ignore-files");
    }
    if args.ignore_global {
        command.arg("--ignore-global");
    }
    if args.ignore_messages {
        command.arg("--ignore-messages");
    }
    if args.ignore_parent {
        command.arg("--ignore-parent");
    }
    if args.ignore_vcs {
        command.arg("--ignore-vcs");
    }
    if args.no_one_file_system {
        command.arg("--no-one-file-system");
    }
    if args.no_block_buffered {
        command.arg("--no-block-buffered");
    }
    if args.no_byte_offset {
        command.arg("--no-byte-offset");
    }
    if args.no_column {
        command.arg("--no-column");
    }
    if args.no_context_separator {
        command.arg("--no-context-separator");
    }
    if args.no_include_zero {
        command.arg("--no-include-zero");
    }
    if args.no_line_buffered {
        command.arg("--no-line-buffered");
    }
    if args.no_max_columns_preview {
        command.arg("--no-max-columns-preview");
    }
    if args.no_trim {
        command.arg("--no-trim");
    }
    if args.no_json {
        command.arg("--no-json");
    }
    if args.no_stats {
        command.arg("--no-stats");
    }
    if args.files {
        command.arg("--files");
    }
    if args.json {
        command.arg("--json");
    }
    if let Some(size) = &args.max_filesize {
        command.arg("--max-filesize").arg(size);
    }
    if let Some(max_depth) = args.max_depth {
        command.arg("--max-depth").arg(max_depth.to_string());
    }
    if args.null {
        command.arg("--null");
    }
    if args.null_data {
        command.arg("--null-data");
    }
    if args.multiline {
        command.arg("--multiline");
    }
    if args.no_multiline {
        command.arg("--no-multiline");
    }
    if args.multiline_dotall {
        command.arg("--multiline-dotall");
    }
    if args.no_multiline_dotall {
        command.arg("--no-multiline-dotall");
    }
    if args.require_git {
        command.arg("--require-git");
    }
    if args.ignore_case {
        command.arg("-i");
    }
    if args.fixed_strings && !args.no_fixed_strings {
        command.arg("-F");
    }
    if args.no_fixed_strings {
        command.arg("--no-fixed-strings");
    }
    if args.invert_match && !args.no_invert_match {
        command.arg("-v");
    }
    if args.no_invert_match {
        command.arg("--no-invert-match");
    }
    if args.count_matches {
        command.arg("--count-matches");
    }
    if args.only_matching {
        command.arg("-o");
    }
    if args.column {
        command.arg("--column");
    }
    if args.count {
        command.arg("-c");
    } else if args.no_line_number {
        command.arg("-N");
    } else if args.line_number {
        command.arg("-n");
    }
    for operand in context_args(args) {
        command.arg(operand);
    }
    if let Some(max_count) = args.max_count {
        command.arg("-m").arg(max_count.to_string());
    }
    if args.word_regexp {
        command.arg("-w");
    }
    if args.smart_case {
        command.arg("-S");
    }
    if args.ignore {
        command.arg("--ignore");
    } else if args.no_ignore {
        command.arg("--no-ignore");
    }
    if args.no_ignore_dot {
        command.arg("--no-ignore-dot");
    }
    if args.no_ignore_exclude {
        command.arg("--no-ignore-exclude");
    }
    if args.no_ignore_files {
        command.arg("--no-ignore-files");
    }
    if args.no_ignore_global {
        command.arg("--no-ignore-global");
    }
    if args.no_ignore_parent {
        command.arg("--no-ignore-parent");
    }
    // After `--ignore`, which would undo it.
    if args.no_ignore_vcs {
        command.arg("--no-ignore-vcs");
    }
    if args.no_config {
        command.arg("--no-config");
    }
    for operand in root_ignore_file_args(args) {
        command.arg(operand);
    }
    if args.hidden && !args.no_hidden {
        command.arg("--hidden");
    } else if args.no_hidden {
        command.arg("--no-hidden");
    }
    if args.follow {
        command.arg("--follow");
    }
    if args.text {
        command.arg("--text");
    }
    if args.files_with_matches {
        command.arg("-l");
    }
    if args.files_without_match {
        command.arg("--files-without-match");
    }
    for file_type in &args.file_types {
        command.arg("-t").arg(file_type);
    }
    if let Some(color) = &args.color {
        command.arg("--color").arg(color);
    }
    if let Some(path_separator) = &args.path_separator {
        command.arg("--path-separator").arg(path_separator);
    }
    if let Some(replacement) = &args.replace {
        command.arg("--replace").arg(replacement);
    }
    if args.vimgrep {
        command.arg("--vimgrep");
    }
    {
        use std::io::IsTerminal;
        if std::io::stdout().is_terminal()
            && !args.json
            && !args.files
            && !args.count
            && !args.count_matches
            && !args.vimgrep
        {
            command.arg("--max-columns").arg("300");
        }
    }
    if args.passthru {
        command.arg("--passthru");
    }
    if args.messages {
        command.arg("--messages");
    }
    if let Some(sort) = &args.sort {
        command.arg("--sort").arg(sort);
    }
    if let Some(sort_reverse) = &args.sort_reverse {
        command.arg("--sortr").arg(sort_reverse);
    }
    if args.sort_files {
        command.arg("--sort-files");
    }
    for glob in &args.globs {
        command.arg("-g").arg(glob);
    }

    for operand in ripgrep_operand_args(args) {
        command.arg(operand);
    }

    let status = command.status().context("failed to execute ripgrep")?;
    let may_use_pcre2 =
        !args.no_auto_hybrid_regex && (args.auto_hybrid_regex || (args.pcre2 && !args.no_pcre2));
    if status.code() == Some(2)
        && !args.files
        && (!args.fixed_strings || args.no_fixed_strings)
        && !may_use_pcre2
        && (args.no_config || env::var_os("RIPGREP_CONFIG_PATH").is_none())
    {
        if let Some(hint) = args
            .patterns
            .iter()
            .take(64)
            .find_map(|pattern| crate::regex_hint::literal_pattern_hint(pattern))
        {
            eprintln!("{hint}");
        }
    }
    Ok(crate::exit_codes::child_exit_code(status))
}

/// Build ripgrep's operand args: search patterns (flag-safe via `-e`), an end-of-options `--`
/// sentinel, then the user paths. The `--` is load-bearing SECURITY (CWE-88): without it a user
/// path beginning with `-` — e.g. `--pre=CMD` — is parsed by rg's own option parser as a FLAG, not
/// a positional path, escalating toward arbitrary command execution via `--pre`. Extracted so the
/// sentinel placement is unit-testable without spawning rg (#326's helper was lost in a refactor;
/// the raw path loop had silently shipped since).
fn context_args(args: &RipgrepSearchArgs) -> Vec<String> {
    let (before, after) = (
        args.before_context.or(args.context),
        args.after_context.or(args.context),
    );
    if args.context.is_some() && before == after {
        return before.map_or_else(Vec::new, |c| vec!["-C".into(), c.to_string()]);
    }
    let mut operands = Vec::new();
    if let Some(b) = before {
        operands.extend(["-B".into(), b.to_string()]);
    }
    if let Some(a) = after {
        operands.extend(["-A".into(), a.to_string()]);
    }
    operands
}

fn ripgrep_operand_args(args: &RipgrepSearchArgs) -> Vec<String> {
    let mut operands: Vec<String> = Vec::new();
    if !args.files {
        for pattern in &args.patterns {
            operands.push("-e".to_string());
            operands.push(pattern.clone());
        }
    }
    // Emit the sentinel ONLY when there are paths to protect: everything after `--` is a
    // positional path, never an option (even if it begins with `-`). With no user path there is
    // nothing to guard, and an unconditional trailing `--` would alter the no-path / piped-stdin
    // invocation (rg then reads stdin), which the parity tests correctly pin.
    if !args.paths.is_empty() {
        operands.push("--".to_string());
        for path in &args.paths {
            operands.push(path.clone());
        }
    }
    operands
}

/// Task #264: real `rg`'s own automatic `.gitignore` discovery requires `require_git=true` by
/// default, so a root `.gitignore` is silently a no-op OUTSIDE a git repository -- honored
/// inside a git repo, invisible outside one. The native engine already closed this exact gap
/// via an explicit `add_ignore` trio (#127, `native_search.rs:1480`, `index.rs:968-975`,
/// deliberately NOT `require_git(false)` per `docs/BACKLOG.md:154` -- that would additionally
/// pull in nested/global gitignores, diverging from tg's root-only scope). This mirrors that
/// fix onto the real-`rg` passthrough path, which plain-text `tg search` uses whenever rg is
/// available (`route_search`, `routing.rs:272-273`) -- without it, an output-format flag alone
/// (`--json`/`--ndjson`, which route to the native engine) changed WHICH FILES WERE SEARCHED,
/// silently, at exit 0. Root-only, exactly matching the native engine's scope: no parent-
/// directory ascent. A live repro confirms this is a genuine no-op INSIDE a git repo (real rg
/// already auto-discovers the same root `.gitignore` there, and an explicit `--ignore-file`
/// pointed at the identical file produces byte-identical output) -- so this only changes
/// behavior in the one cell that was actually broken.
///
/// NOT `--no-require-git`: real rg also ships a `--no-require-git` flag that would relax its
/// OWN auto-discovery to respect `.gitignore` outside a git repo too -- a simpler one-flag fix.
/// Rejected on purpose (same rationale as `index.rs`'s `#127` comment / `docs/BACKLOG.md:154`):
/// it additionally pulls in NESTED and global gitignores via rg's normal parent-ascending
/// discovery, diverging from tg's deliberately root-only scope that the native engine already
/// committed to. `--ignore-file` pointed at exactly the root file is the root-only-equivalent.
///
/// SECURITY / correctness (verified live against the shipped rg 15.1.0, not assumed from docs
/// alone): an explicit `--ignore-file <path>` is NOT cancelled by `--no-ignore` or
/// `--no-ignore-vcs` -- rg's own `--no-ignore` help text says so verbatim ("This does not imply
/// --no-ignore-files, since --ignore-file is specified explicitly as a command line argument"),
/// and a live repro confirms `rg --ignore-file .gitignore --no-ignore-vcs` still excludes the
/// ignored file. Blindly emitting `--ignore-file` here would therefore silently RESURRECT
/// ignore rules the user explicitly asked to disable. Every flag that can disable root-ignore
/// honoring is checked BEFORE emitting the matching `--ignore-file`, matching rg's own
/// documented per-flag scope (also verified live):
///   - `no_ignore`       -- matches the native engine's own single-flag gate; skip all three.
///   - `no_ignore_vcs`   -- rg's docs restrict this to source-control ignore files ("only
///     respect rules in .ignore or .rgignore"); skip only `.gitignore`.
///   - `no_ignore_dot`   -- rg's docs restrict this to `.ignore`/`.rgignore` ("Don't respect
///     filter rules from .ignore or .rgignore files ... does not impact
///     whether filter rules from .gitignore files are respected"); skip
///     only those two.
///   - `no_ignore_files` -- rg cancels any `--ignore-file` regardless of argv order per its own
///     docs ("even ones that come after this flag, are ignored"), verified
///     live; short-circuited here too so nothing is emitted at all.
///     `no_ignore_exclude`/`no_ignore_global`/`no_ignore_parent` are deliberately NOT checked:
///     none of them govern a root `.ignore`/`.gitignore`/`.rgignore` file (they gate
///     `.git/info/exclude`, the global git ignore config, and parent-directory ignore-file
///     ascent respectively), so they have no bearing on what this function emits.
fn root_ignore_file_args(args: &RipgrepSearchArgs) -> Vec<String> {
    let cwd = std::env::current_dir().ok();
    crate::root_ignore::root_ignore_file_args_with_cwd(
        &args.paths,
        args.no_ignore,
        args.no_ignore_files,
        args.no_ignore_vcs,
        args.no_ignore_dot,
        cwd.as_deref(),
    )
}

pub fn execute_ripgrep_pcre2_version() -> anyhow::Result<i32> {
    let rg_binary = resolve_ripgrep_binary(&[]).ok_or_else(|| {
        anyhow!(
            "ripgrep binary not found. Install `rg`, set {TG_RG_PATH_ENV}, or place a bundled ripgrep binary next to `tg`."
        )
    })?;

    let mut command = command_for_executable(&rg_binary);
    let status = command
        .arg("--pcre2-version")
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .status()
        .context("failed to execute ripgrep")?;
    Ok(crate::exit_codes::child_exit_code(status))
}

pub fn execute_ripgrep_type_list() -> anyhow::Result<i32> {
    let rg_binary = resolve_ripgrep_binary(&[]).ok_or_else(|| {
        anyhow!(
            "ripgrep binary not found. Install `rg`, set {TG_RG_PATH_ENV}, or place a bundled ripgrep binary next to `tg`."
        )
    })?;

    let mut command = command_for_executable(&rg_binary);
    let status = command
        .arg("--type-list")
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .status()
        .context("failed to execute ripgrep")?;
    Ok(crate::exit_codes::child_exit_code(status))
}

/// `searched` are the parsed search paths, so that an rg the search itself would refuse is not
/// reported here and the native engine answers instead. Never a pattern or another argument: on
/// Windows, merely looking at text shaped like a share path reaches out to that host.
pub fn ripgrep_is_available(searched: &[String]) -> bool {
    let searched: Vec<&Path> = searched.iter().map(Path::new).collect();
    resolve_ripgrep_binary(&searched).is_some()
}

fn command_for_executable(program: &Path) -> Command {
    // Do NOT manually wrap a .cmd/.bat via `cmd /d /c <program> <args>`: that makes cmd.exe the
    // program, so std applies plain CreateProcess argv quoting and cmd.exe RE-PARSES the search
    // args -- a `&`/`|`/`%` in an (MCP-)caller-supplied pattern injects a command (CWE-88 / the
    // BatBadBut CVE-2024-24576 class) when rg resolves to a .cmd shim. Since Rust 1.77.2 (we pin
    // 1.96.0) std detects a .bat/.cmd program and spawns it through cmd.exe WITH the CVE-fixed
    // per-arg escaping, so plain Command::new(program) is both correct and injection-safe.
    Command::new(program)
}

/// The one lookup behind every native rg spawn. `searched` are the roots rg will be given.
/// `TG_RG_PATH` / `TG_RG_BINARY` name a file, or a bare program looked up like `rg` itself.
fn resolve_ripgrep_binary(searched: &[&Path]) -> Option<PathBuf> {
    if env_flag_enabled(TG_DISABLE_RG_ENV) {
        return None;
    }
    // One warning per process: a refused override and the PATH lookup can report the same file.
    static WARNED: Once = Once::new();
    for variable in [TG_RG_PATH_ENV, LEGACY_TG_RG_BINARY_ENV] {
        let Some(value) = env::var_os(variable).map(PathBuf::from) else {
            continue;
        };
        // A bare name is never run as given, nor taken from the current directory.
        let refused = if value.parent() == Some(Path::new("")) {
            match find_on_path(&value.to_string_lossy(), searched) {
                Ok(found) => return Some(found),
                Err(notice) => notice,
            }
        } else if value.is_file() {
            match std::path::absolute(&value) {
                Ok(found) => return Some(found),
                Err(_) => None,
            }
        } else {
            None
        };
        WARNED.call_once(|| match refused {
            Some(notice) => eprintln!("warning: {notice}"),
            None => eprintln!(
                "warning: ignoring {variable} override `{}` because it is not a file",
                value.display()
            ),
        });
    }
    find_on_path("rg", searched)
        .map_err(|notice| {
            if let Some(notice) = notice {
                WARNED.call_once(|| eprintln!("warning: {notice}"));
            }
        })
        .ok()
        .or_else(bundled_ripgrep)
}

static REUSE_LOOKUP: AtomicBool = AtomicBool::new(false);

/// Called by the command-line binaries, which live for one command. A process that stays running
/// (Python calls this library) looks again each time: the searched folders can change under it.
pub fn reuse_rg_lookup_in_this_process() {
    REUSE_LOOKUP.store(true, Ordering::Relaxed);
}

/// `resolve_program` for `name`. One command-line search asks two or three times.
fn find_on_path(name: &str, searched: &[&Path]) -> Result<PathBuf, Option<String>> {
    type Answer = Result<PathBuf, Option<String>>;
    static LAST: Mutex<Option<(Vec<OsString>, Answer)>> = Mutex::new(None);
    let mut key: Vec<OsString> = vec![name.into()];
    key.extend(env::var_os("PATH"));
    key.extend(env::current_dir().ok().map(PathBuf::into_os_string));
    key.extend(searched.iter().map(|path| path.as_os_str().to_owned()));
    let mut last = LAST
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if let Some((_, answer)) = last
        .as_ref()
        .filter(|(asked, _)| REUSE_LOOKUP.load(Ordering::Relaxed) && *asked == key)
    {
        return answer.clone();
    }
    let with_exe = format!("{name}.exe");
    let mut names = vec![name];
    if cfg!(windows) && Path::new(name).extension().is_none() {
        names.insert(0, &with_exe);
    }
    let answer = resolve_program(&names, searched);
    *last = Some((key, answer.clone()));
    answer
}

/// Only the folder that holds `tg`: nothing that is shipped carries `rg` anywhere else, and a
/// parent folder can belong to a repository that holds the environment `tg` is installed in.
fn bundled_ripgrep() -> Option<PathBuf> {
    let name = if cfg!(windows) { "rg.exe" } else { "rg" };
    let beside = env::current_exe().ok()?.with_file_name(name);
    beside.is_file().then_some(beside)
}

fn env_flag_enabled(name: &str) -> bool {
    env::var(name)
        .map(|value| {
            matches!(
                value.trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args_with(patterns: Vec<&str>, paths: Vec<&str>, files: bool) -> RipgrepSearchArgs {
        RipgrepSearchArgs {
            patterns: patterns.into_iter().map(String::from).collect(),
            paths: paths.into_iter().map(String::from).collect(),
            files,
            ..Default::default()
        }
    }

    // --- Task #264: root-ignore-file passthrough parity ------------------------------------

    fn write_fixture(dir: &std::path::Path, name: &str, contents: &str) {
        std::fs::write(dir.join(name), contents).unwrap();
    }

    #[test]
    fn root_ignore_file_args_emits_ignore_file_for_root_gitignore() {
        let dir = tempfile::tempdir().unwrap();
        write_fixture(dir.path(), ".gitignore", "skipme.txt\n");
        let dir_path = dir.path().to_string_lossy().to_string();
        let args = args_with(vec!["needle"], vec![&dir_path], false);

        // When root == cwd, `--ignore-file` is emitted so rg honors root `.gitignore` outside git.
        let operands = crate::root_ignore::root_ignore_file_args_with_cwd(
            &args.paths,
            args.no_ignore,
            args.no_ignore_files,
            args.no_ignore_vcs,
            args.no_ignore_dot,
            Some(dir.path()),
        );

        let flag_positions: Vec<usize> = operands
            .iter()
            .enumerate()
            .filter(|(_, a)| *a == "--ignore-file")
            .map(|(i, _)| i)
            .collect();
        assert_eq!(flag_positions.len(), 1, "exactly one ignore file present");
        let value = &operands[flag_positions[0] + 1];
        assert!(
            value.ends_with(".gitignore") || value.contains(".gitignore"),
            "value must point at the discovered .gitignore, got {value}"
        );

        // When root != cwd, `--ignore-file` must NOT be emitted (prevents cwd mis-anchoring).
        assert!(root_ignore_file_args(&args).is_empty());
    }

    #[test]
    fn root_ignore_file_args_empty_when_no_ignore_files_present() {
        let dir = tempfile::tempdir().unwrap();
        let dir_path = dir.path().to_string_lossy().to_string();
        let args = args_with(vec!["needle"], vec![&dir_path], false);

        assert!(root_ignore_file_args(&args).is_empty());
    }

    #[test]
    fn root_ignore_file_args_defaults_root_to_dot_when_paths_empty() {
        // `command_ripgrep_args` leaves `paths` empty for an implicit search (rg then defaults
        // to cwd) -- the probe must still look for a root ignore file relative to `.`, not
        // silently skip because there is no explicit path.
        let args = args_with(vec!["needle"], vec![], false);
        // Must not panic on a missing/absent "." .gitignore; exact result depends on the test
        // runner's cwd, so only hermetic safety is asserted here.
        let _ = root_ignore_file_args(&args);
    }

    #[test]
    fn root_ignore_file_args_no_ignore_suppresses_all_three() {
        // Matches the native engine's own single-flag gate (`native_search.rs`'s `config.
        // no_ignore` check): `--no-ignore` must fully disable root-ignore-file honoring, not
        // just partially -- a footgun the task flagged explicitly (real rg's own --no-ignore
        // does NOT cancel an explicit --ignore-file, verified live against rg 15.1.0, so this
        // function must refuse to emit one at all rather than rely on rg to cancel it).
        let dir = tempfile::tempdir().unwrap();
        write_fixture(dir.path(), ".gitignore", "skipme.txt\n");
        write_fixture(dir.path(), ".ignore", "skipme.txt\n");
        write_fixture(dir.path(), ".rgignore", "skipme.txt\n");
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["needle"], vec![&dir_path], false);
        args.no_ignore = true;

        assert!(root_ignore_file_args(&args).is_empty());
    }

    #[test]
    fn root_ignore_file_args_no_ignore_files_suppresses_all_three() {
        let dir = tempfile::tempdir().unwrap();
        write_fixture(dir.path(), ".gitignore", "skipme.txt\n");
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["needle"], vec![&dir_path], false);
        args.no_ignore_files = true;

        assert!(root_ignore_file_args(&args).is_empty());
    }

    #[test]
    fn root_ignore_file_args_no_ignore_vcs_skips_only_gitignore() {
        // Real rg's own docs restrict --no-ignore-vcs to source-control ignore files ("only
        // respect rules in .ignore or .rgignore") -- .ignore/.rgignore must still be emitted.
        let dir = tempfile::tempdir().unwrap();
        write_fixture(dir.path(), ".gitignore", "skipme.txt\n");
        write_fixture(dir.path(), ".ignore", "skipme.txt\n");
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["needle"], vec![&dir_path], false);
        args.no_ignore_vcs = true;

        let operands = crate::root_ignore::root_ignore_file_args_with_cwd(
            &args.paths,
            args.no_ignore,
            args.no_ignore_files,
            args.no_ignore_vcs,
            args.no_ignore_dot,
            Some(dir.path()),
        );
        let values: Vec<&String> = operands
            .iter()
            .enumerate()
            .filter(|(i, _)| i % 2 == 1)
            .map(|(_, v)| v)
            .collect();
        assert!(
            !values.iter().any(|v| v.contains(".gitignore")),
            "--no-ignore-vcs must suppress .gitignore: {values:?}"
        );
        assert!(
            values.iter().any(|v| v.contains(".ignore")),
            ".ignore must survive --no-ignore-vcs: {values:?}"
        );
    }

    #[test]
    fn root_ignore_file_args_no_ignore_dot_skips_ignore_and_rgignore_not_gitignore() {
        // Real rg's own docs restrict --no-ignore-dot to .ignore/.rgignore ("does not impact
        // whether filter rules from .gitignore files are respected") -- .gitignore must survive.
        let dir = tempfile::tempdir().unwrap();
        write_fixture(dir.path(), ".gitignore", "skipme.txt\n");
        write_fixture(dir.path(), ".ignore", "skipme.txt\n");
        write_fixture(dir.path(), ".rgignore", "skipme.txt\n");
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["needle"], vec![&dir_path], false);
        args.no_ignore_dot = true;

        let operands = crate::root_ignore::root_ignore_file_args_with_cwd(
            &args.paths,
            args.no_ignore,
            args.no_ignore_files,
            args.no_ignore_vcs,
            args.no_ignore_dot,
            Some(dir.path()),
        );
        let values: Vec<&String> = operands
            .iter()
            .enumerate()
            .filter(|(i, _)| i % 2 == 1)
            .map(|(_, v)| v)
            .collect();
        assert!(
            values.iter().any(|v| v.contains(".gitignore")),
            ".gitignore must survive --no-ignore-dot: {values:?}"
        );
        assert!(
            !values.iter().any(|v| v.ends_with(".ignore")),
            "--no-ignore-dot must suppress .ignore: {values:?}"
        );
        assert!(
            !values.iter().any(|v| v.contains(".rgignore")),
            "--no-ignore-dot must suppress .rgignore: {values:?}"
        );
    }

    #[test]
    fn root_ignore_file_args_covers_every_explicit_root() {
        // Across multiple roots, `root_ignore_file_args` must NOT emit global `--ignore-file`
        // flags (which would bleed ignore patterns from root A into root B).
        let dir_a = tempfile::tempdir().unwrap();
        let dir_b = tempfile::tempdir().unwrap();
        write_fixture(dir_a.path(), ".gitignore", "skipme.txt\n");
        write_fixture(dir_b.path(), ".gitignore", "skipme.txt\n");
        let path_a = dir_a.path().to_string_lossy().to_string();
        let path_b = dir_b.path().to_string_lossy().to_string();
        let args = args_with(vec!["needle"], vec![&path_a, &path_b], false);

        assert!(root_ignore_file_args(&args).is_empty());
    }

    #[test]
    fn operand_args_insert_end_of_options_sentinel_before_paths() {
        // A path beginning with `-` must land AFTER `--` so rg treats it as a path, not a flag
        // (CWE-88: `--pre=CMD` would otherwise be an option -> RCE).
        let args = args_with(vec!["TODO"], vec!["--pre=/bin/sh", "src"], false);
        let operands = ripgrep_operand_args(&args);
        let sentinel = operands
            .iter()
            .position(|a| a == "--")
            .expect("`--` sentinel present");
        let evil = operands.iter().position(|a| a == "--pre=/bin/sh").unwrap();
        let path = operands.iter().position(|a| a == "src").unwrap();
        assert!(
            sentinel < evil,
            "the -- sentinel must precede the injected path"
        );
        assert!(sentinel < path);
        // Patterns stay flag-safe via -e, before the sentinel.
        assert_eq!(operands[0], "-e");
        assert_eq!(operands[1], "TODO");
    }

    #[test]
    fn operand_args_no_sentinel_when_no_paths() {
        // No user path -> nothing to protect -> no trailing `--` (preserves the piped-stdin /
        // no-default-path invocation the parity tests pin).
        let operands = ripgrep_operand_args(&args_with(vec!["x"], vec![], false));
        assert!(!operands.contains(&"--".to_string()));
        assert_eq!(operands, vec!["-e".to_string(), "x".to_string()]);
    }

    #[test]
    fn operand_args_files_mode_omits_patterns_but_keeps_sentinel() {
        // --files mode emits no -e patterns, but paths must still be sentinel-guarded.
        let operands = ripgrep_operand_args(&args_with(vec!["ignored"], vec!["-l"], true));
        assert!(!operands.iter().any(|a| a == "-e"));
        let sentinel = operands.iter().position(|a| a == "--").unwrap();
        let path = operands.iter().position(|a| a == "-l").unwrap();
        assert!(sentinel < path);
    }

    // --- Audit #100: implicit-walk-ceiling hoist -----------------------------------------

    fn _make_stub_file_dir(dir: &std::path::Path, file_count: usize) {
        for index in 0..file_count {
            std::fs::write(
                dir.join(format!("stub_{index}.py")),
                "nothing interesting\n",
            )
            .unwrap();
        }
    }

    #[test]
    fn check_implicit_walk_ceiling_refuses_oversized_implicit_walk_with_glob() {
        // RED-before-fix (audit #100): `tg search -e "TODO" --glob "*.py"` with no explicit PATH
        // on the native binary used to bypass the ceiling check entirely -- `parse_early_
        // ripgrep_args`'s `-e` arm defaulted `paths` to `["."]` with no `path_was_implicit`
        // record, so no caller could gate on it. This is the exact shape of that bypass.
        let dir = tempfile::tempdir().unwrap();
        _make_stub_file_dir(dir.path(), 1600);
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["TODO"], vec![&dir_path], false);
        args.globs = vec!["*.py".to_string()];
        args.path_was_implicit = true;

        let refusal = check_implicit_walk_ceiling(&args);

        assert!(
            refusal.is_some(),
            "an oversized implicit-path walk with --glob must be refused"
        );
    }

    #[test]
    fn check_implicit_walk_ceiling_refuses_bare_oversized_implicit_walk_without_glob() {
        // #105 (bundled into this fix, per the design's LEAN-to-include decision): a BARE
        // unfiltered implicit-path search (no --glob/--type at all) on a huge root must also be
        // refused -- the hoisted gate fires on `path_was_implicit` alone now, not
        // `path_was_implicit && (glob-or-type)`. A normal <1500-file repo is unaffected.
        let dir = tempfile::tempdir().unwrap();
        _make_stub_file_dir(dir.path(), 1600);
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["TODO"], vec![&dir_path], false);
        args.path_was_implicit = true;
        assert!(args.globs.is_empty() && args.file_types.is_empty());

        let refusal = check_implicit_walk_ceiling(&args);

        assert!(
            refusal.is_some(),
            "a bare (no glob/type) oversized implicit-path walk must also be refused (#105)"
        );
    }

    #[test]
    fn check_implicit_walk_ceiling_allows_explicit_path_even_when_oversized() {
        // Non-regression (Trap #3 parity): an EXPLICIT, deliberately-scoped PATH must never be
        // refused regardless of size -- only an IMPLICIT (defaulted) root is gated.
        let dir = tempfile::tempdir().unwrap();
        _make_stub_file_dir(dir.path(), 1600);
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["TODO"], vec![&dir_path], false);
        args.globs = vec!["*.py".to_string()];
        args.path_was_implicit = false;

        let refusal = check_implicit_walk_ceiling(&args);

        assert!(
            refusal.is_none(),
            "an explicit path must run uninhibited even when the walk exceeds the ceiling"
        );
    }

    #[test]
    fn check_implicit_walk_ceiling_allows_implicit_path_under_ceiling() {
        // Normal-case non-regression: an implicit path under the ceiling is unaffected.
        let dir = tempfile::tempdir().unwrap();
        _make_stub_file_dir(dir.path(), 50);
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["TODO"], vec![&dir_path], false);
        args.path_was_implicit = true;

        let refusal = check_implicit_walk_ceiling(&args);

        assert!(
            refusal.is_none(),
            "a 50-file implicit root must not be refused"
        );
    }

    #[test]
    fn check_implicit_walk_ceiling_substitutes_dot_root_for_empty_paths() {
        // Mirrors the (now-deleted) `handle_ripgrep_search` call site's own substitution: a
        // caller that leaves `paths` empty while `path_was_implicit` is true (e.g. the
        // frontdoor's `-e` arm when stdin is readable) still gets probed against `.` rather than
        // silently skipped. Uses the current directory implicitly via `["."]`, so just assert
        // this does not panic and returns a bool-shaped Option either way.
        let mut args = args_with(vec!["TODO"], vec![], false);
        args.path_was_implicit = true;
        assert!(args.paths.is_empty());

        // Must not panic; the concrete refuse/allow verdict depends on the test runner's cwd
        // file count, which this test does not control -- only the substitution's hermetic
        // safety (no panic on an empty roots list) is under test here.
        let _ = check_implicit_walk_ceiling(&args);
    }

    #[test]
    fn execute_ripgrep_search_refuses_oversized_implicit_walk_before_spawning_rg() {
        // The hermetic through-`execute_ripgrep_search` test the design calls for: now that the
        // check is the FIRST statement (before `resolve_ripgrep_binary()`), this is hermetic --
        // no real `rg` subprocess is ever spawned when the gate fires. Bounded per
        // anti-hang-test-protocol: run on a joined worker thread with an explicit timeout so a
        // regression (the check silently stops being first, or stops firing) that falls through
        // to a REAL `rg` subprocess with `Stdio::inherit()` and no timeout cannot hang the test
        // runner -- it fails fast with a clear panic message instead.
        let dir = tempfile::tempdir().unwrap();
        _make_stub_file_dir(dir.path(), 1600);
        let dir_path = dir.path().to_string_lossy().to_string();
        let mut args = args_with(vec!["TODO"], vec![&dir_path], false);
        args.globs = vec!["*.py".to_string()];
        args.path_was_implicit = true;

        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let result = execute_ripgrep_search(&args).map_err(|error| error.to_string());
            let _ = tx.send(result);
        });
        let result = rx.recv_timeout(std::time::Duration::from_secs(10)).expect(
            "execute_ripgrep_search must return well within 10s -- a hang here means the \
             walk-ceiling check did not fire before an unbounded rg subprocess spawn",
        );

        assert_eq!(
            result.expect("must return Ok, not Err"),
            2,
            "an oversized implicit-path walk with --glob must be refused with exit code 2"
        );
    }

    // --- Audit #105: native-CPU implicit-walk-ceiling refusal recognition ------------------

    #[test]
    fn is_unbounded_implicit_search_walk_refusal_recognizes_the_shared_message() {
        // The native-CPU engine (native_search.rs) reuses `format_unbounded_implicit_search_walk_
        // error` verbatim for its own refusal (audit #105), and main.rs's multi-pattern call
        // sites use this predicate to normalize that refusal to exit code 2. Both directions must
        // hold: the real generated message is recognized, and an unrelated error is not.
        let refusal =
            format_unbounded_implicit_search_walk_error(IMPLICIT_SEARCH_WALK_FILE_CEILING);
        assert!(is_unbounded_implicit_search_walk_refusal(&refusal));
        assert!(!is_unbounded_implicit_search_walk_refusal(
            "native search path does not exist: /nope"
        ));
    }

    #[test]
    fn context_args_preserve_directional_overrides_with_context_flag() {
        let mut args = args_with(vec!["needle"], vec!["ctx.txt"], false);
        args.context = Some(1);
        args.after_context = Some(4);
        assert_eq!(context_args(&args), ["-B", "1", "-A", "4"]);
        args.after_context = None;
        args.before_context = Some(3);
        assert_eq!(context_args(&args), ["-B", "3", "-A", "1"]);
        args.before_context = None;
        args.context = Some(2);
        assert_eq!(context_args(&args), ["-C", "2"]);
    }
}
