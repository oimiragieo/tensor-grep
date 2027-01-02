use crate::backend_ast::{AstBackend, AstCliFileMatches};
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

#[path = "../backend_ast_workflow_new_args.rs"]
mod new_args;
#[path = "../backend_ast_workflow_scaffold.rs"]
mod scaffold;
#[path = "../backend_ast_workflow_rules.rs"]
mod workflow_rules;

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct AstProjectConfig {
    #[serde(rename = "ruleDirs", default = "default_rule_dirs")]
    pub rule_dirs: Vec<String>,
    #[serde(rename = "testDirs", default = "default_test_dirs")]
    pub test_dirs: Vec<String>,
    #[serde(default = "default_language")]
    pub language: String,
}

fn default_rule_dirs() -> Vec<String> {
    vec!["rules".to_string()]
}

fn default_test_dirs() -> Vec<String> {
    vec!["tests".to_string()]
}

fn default_language() -> String {
    "python".to_string()
}

/// Schema discriminator for the persisted project cache
/// (`.tg_cache/ast/project_data_v6*.json`). Bumped to 4 by C4-F6: caches now
/// carry `rule_file_sha256` and `test_file_sha256` digests and validate exact
/// mtimes (`!=`) + content hashes instead of `actual > recorded`. Any cache
/// whose discriminator is absent/old is REBUILT from source (`load_cache`
/// returns None -> `load_project_data` rediscovers).
const PROJECT_DATA_V6_SCHEMA_VERSION: u32 = 4;

/// Version of caches written before the M16 schema bump (or by anything that
/// omits the field). Deliberately NOT the current version, so a legacy cache
/// fails the read-time version gate instead of silently serving stale rules.
fn default_project_data_schema_version() -> u32 {
    1
}

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
pub struct AstRuleSpec {
    pub id: String,
    /// Primary member pattern. For a composite (multi-pattern `any`-of) rule
    /// this is the FIRST member; for a single-pattern rule it is the only one.
    pub pattern: String,
    /// Additional member patterns for composite (multi-pattern `any`-of) rules.
    /// Empty for single-pattern rules. Pre-M16 caches serialize without this
    /// field, hence `#[serde(default)]`.
    #[serde(default)]
    pub patterns: Vec<String>,
    /// Finding severity, mirrored from the Python project-scan twin
    /// (`cli/ast_workflows.py:_load_rule_specs_and_meta`): item -> payload ->
    /// "warning".
    #[serde(default = "default_rule_severity")]
    pub severity: String,
    /// Finding message (item -> payload -> "").
    #[serde(default)]
    pub message: String,
    pub language: String,
}

fn default_rule_severity() -> String {
    "warning".to_string()
}

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
pub struct ValidationMetadata {
    pub rule_files: HashMap<String, u64>,
    pub test_files: HashMap<String, u64>,
    pub tree_dirs: HashMap<String, u64>,
    #[serde(default)]
    pub rule_file_sha256: HashMap<String, String>,
    #[serde(default)]
    pub test_file_sha256: HashMap<String, String>,
}

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq)]
pub struct ProjectDataV6 {
    pub project_cfg: serde_json::Value,
    pub rule_specs: Vec<AstRuleSpec>,
    pub candidate_files: Vec<String>,
    pub test_data: Vec<serde_json::Value>,
    pub orchestration_hints: serde_json::Value,
    pub validation_metadata: ValidationMetadata,
    /// Cache schema discriminator; see `PROJECT_DATA_V6_SCHEMA_VERSION`.
    #[serde(default = "default_project_data_schema_version")]
    pub cache_schema_version: u32,
    /// Canonicalized config path cleaned via `clean_windows_extended_path`.
    #[serde(default)]
    pub config_path: String,
    /// Lowercase hex SHA-256 of the raw config file bytes.
    #[serde(default)]
    pub config_sha256: String,
}

pub struct AstWorkflowOrchestrator {
    pub root_dir: PathBuf,
    pub config_path: PathBuf,
}

#[derive(Debug, Clone)]
struct BatchTestSnippet {
    case_key: String,
    snippet: String,
    expected_match: bool,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "command", content = "args")]
pub enum SessionRequest {
    #[serde(rename = "scan")]
    Scan { config_path: Option<String> },
    #[serde(rename = "test")]
    Test { config_path: Option<String> },
    #[serde(rename = "defs")]
    Defs {
        path: String,
        symbol: String,
        provider: String,
    },
    #[serde(rename = "refs")]
    Refs {
        path: String,
        symbol: String,
        provider: String,
    },
    #[serde(rename = "context")]
    Context { path: String, query: String },
    #[serde(rename = "stop")]
    Stop,
}

/// A client and a resident worker of different versions do not use each other's answers.
pub const WORKER_VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Serialize, Deserialize)]
pub struct AuthenticatedSessionRequest {
    pub token: String,
    #[serde(default)]
    pub version: Option<String>,
    pub request: SessionRequest,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct WorkerEndpointMetadata {
    pub port: u16,
    pub token: String,
    pub pid: u32,
    pub repo_root: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AstScanOutcome {
    pub success: bool,
    pub oversized_files: usize,
    /// Names the files that were too large, for the worker to pass on.
    pub oversized_warning: Option<String>,
    /// Set when UTF-16 files were left out, which makes the scan incomplete.
    pub utf16_warning: Option<String>,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionResponse {
    pub success: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub body_len: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub oversized_files: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub oversized_warning: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub utf16_warning: Option<String>,
}

impl SessionResponse {
    fn status(success: bool, error: Option<String>) -> Self {
        Self {
            success,
            version: Some(WORKER_VERSION.to_string()),
            error,
            body_len: None,
            oversized_files: None,
            oversized_warning: None,
            utf16_warning: None,
        }
    }
}

/// Resident worker state to keep metadata and backend warm in memory.
pub struct ResidentAstWorker {
    pub orchestrator: Option<AstWorkflowOrchestrator>,
    pub data: Option<ProjectDataV6>,
    pub backend: AstBackend,
    pub lang_to_files: HashMap<String, Vec<PathBuf>>,
}
impl Default for ResidentAstWorker {
    fn default() -> Self {
        Self::new()
    }
}

impl ResidentAstWorker {
    pub fn new() -> Self {
        Self {
            orchestrator: None,
            data: None,
            backend: AstBackend::new(),
            lang_to_files: HashMap::new(),
        }
    }

    pub fn ensure_project(&mut self, config_path: Option<&str>) -> Result<()> {
        let orchestrator = AstWorkflowOrchestrator::new(config_path)?;
        let (cfg, path, sha256, mtime) = orchestrator.load_config_with_identity_and_mtime()?;
        self.ensure_project_with_loaded_config(orchestrator, cfg, path, sha256, mtime)
    }

    fn ensure_project_with_opened_config(
        &mut self,
        config_root: PathBuf,
        config_path: PathBuf,
        file: fs::File,
        dir: crate::safe_write::AnchoredDirectory,
    ) -> Result<()> {
        let canonical_config_path = crate::clean_windows_extended_path(&config_path);
        let (content, mtime, sha256) =
            crate::editor_plane::read_yaml_from_anchored_file(&dir, file, &config_path)?;
        let (cfg, canonical_config_path, sha256) =
            parse_config_yaml(&content, canonical_config_path, sha256)?;
        let orchestrator = AstWorkflowOrchestrator {
            root_dir: config_root,
            config_path,
        };
        self.ensure_project_with_loaded_config(
            orchestrator,
            cfg,
            canonical_config_path,
            sha256,
            mtime,
        )
    }

    fn ensure_project_with_loaded_config(
        &mut self,
        orchestrator: AstWorkflowOrchestrator,
        cfg: AstProjectConfig,
        config_path: String,
        config_sha256: String,
        config_mtime: SystemTime,
    ) -> Result<()> {
        let reload = match &self.orchestrator {
            Some(existing) => existing.config_path != orchestrator.config_path,
            None => true,
        };

        if reload {
            let data = orchestrator.load_project_data_with_config(
                cfg,
                config_path,
                config_sha256,
                config_mtime,
            )?;
            self.update_data(data);
            self.orchestrator = Some(orchestrator);
        } else {
            let orch = self.orchestrator.as_ref().unwrap();
            match orch.load_cache_with_config(&cfg, &config_path, &config_sha256, config_mtime)? {
                Some(cached) => {
                    if self.data.as_ref() != Some(&cached) {
                        self.update_data(cached);
                    }
                }
                None => {
                    let data = orch.load_project_data_with_config(
                        cfg,
                        config_path,
                        config_sha256,
                        config_mtime,
                    )?;
                    self.update_data(data);
                }
            }
        }

        Ok(())
    }

    fn update_data(&mut self, data: ProjectDataV6) {
        self.lang_to_files.clear();
        for path_str in &data.candidate_files {
            let path = PathBuf::from(path_str);
            for lang in &["python", "javascript", "typescript", "tsx", "rust"] {
                if file_matches_language(&path, lang) {
                    self.lang_to_files
                        .entry(lang.to_string())
                        .or_default()
                        .push(path.clone());
                }
            }
        }
        self.data = Some(data);
    }
}

pub fn handle_ast_scan(config_path: Option<&str>) -> Result<()> {
    let orchestrator = AstWorkflowOrchestrator::new(config_path)?;
    let data = orchestrator.load_project_data()?;
    let backend = AstBackend::new();

    let mut lang_to_files: HashMap<String, Vec<PathBuf>> = HashMap::new();
    for path_str in &data.candidate_files {
        let path = PathBuf::from(path_str);
        for lang in &["python", "javascript", "typescript", "tsx", "rust"] {
            if file_matches_language(&path, lang) {
                lang_to_files
                    .entry(lang.to_string())
                    .or_default()
                    .push(path.clone());
            }
        }
    }

    let mut stdout = std::io::stdout();
    let mut stderr = std::io::stderr();
    let outcome = execute_ast_scan_core_with_writers(
        &orchestrator,
        &data,
        &backend,
        &lang_to_files,
        &mut stdout,
        Some(&mut stderr),
    )?;
    if !outcome.success {
        std::process::exit(1);
    }
    if outcome.utf16_warning.is_some() || outcome.oversized_files > 0 {
        std::process::exit(2);
    }
    Ok(())
}

pub fn execute_ast_scan_core(
    orchestrator: &AstWorkflowOrchestrator,
    data: &ProjectDataV6,
    backend: &AstBackend,
    lang_to_files: &HashMap<String, Vec<PathBuf>>,
    writer: &mut dyn Write,
) -> Result<bool> {
    Ok(
        execute_ast_scan_core_with_stats(orchestrator, data, backend, lang_to_files, writer)?
            .success,
    )
}

pub fn execute_ast_scan_core_with_stats(
    orchestrator: &AstWorkflowOrchestrator,
    data: &ProjectDataV6,
    backend: &AstBackend,
    lang_to_files: &HashMap<String, Vec<PathBuf>>,
    writer: &mut dyn Write,
) -> Result<AstScanOutcome> {
    execute_ast_scan_core_with_writers(orchestrator, data, backend, lang_to_files, writer, None)
}

pub fn execute_ast_scan_core_with_writers(
    orchestrator: &AstWorkflowOrchestrator,
    data: &ProjectDataV6,
    backend: &AstBackend,
    lang_to_files: &HashMap<String, Vec<PathBuf>>,
    writer: &mut dyn Write,
    mut warn_writer: Option<&mut dyn Write>,
) -> Result<AstScanOutcome> {
    writeln!(
        writer,
        "Scanning project using adaptive AST routing based on {}...",
        crate::clean_windows_extended_path(&orchestrator.config_path)
    )?;

    if data.rule_specs.is_empty() {
        writeln!(
            writer,
            "Error: No valid rules found in configured rule directories."
        )?;
        return Ok(AstScanOutcome {
            success: false,
            ..Default::default()
        });
    }

    let mut total_matches = 0;
    let mut matched_rules_count = 0;
    let mut backends_used = BTreeSet::new();
    let mut oversized_paths: HashSet<PathBuf> = HashSet::new();
    // Keyed by file identity so each is counted once; the value is the name to show.
    let mut utf16_paths: BTreeMap<PathBuf, PathBuf> = BTreeMap::new();

    let backend_hints = data
        .orchestration_hints
        .get("backend_hints")
        .and_then(|v| v.as_object());

    for rule in &data.rule_specs {
        let canonical_lang = scaffold::canonicalize_ast_language(&rule.language)?;
        let backend_name = backend_hints
            .and_then(|h| h.get(&rule.id))
            .and_then(|v| v.as_str())
            .unwrap_or("AstBackend");

        if backend_name == "AstBackend"
            && !matches!(
                canonical_lang,
                "python" | "javascript" | "typescript" | "tsx" | "rust"
            )
        {
            crate::backend_ast::resolve_language(canonical_lang)?;
        }

        backends_used.insert(backend_name.to_string());

        // M16 F1: a composite (multi-pattern any-of) rule matches when ANY member
        // matches, and the union is deduplicated by AST NODE SPAN
        // (file, start_byte, end_byte) — the same node matched by several
        // members counts once, but two distinct nodes on the SAME line each
        // count, matching whole-config ast-grep's per-node `any` semantics
        // (measured: `alpha(1); alpha(2)` with members `alpha` + `alpha(1)` =
        // 2 identifier nodes + 1 call node = 3). Files are DISTINCT.
        // Single-pattern rules keep the pre-M16 per-node count exactly
        // (legacy output parity; nothing was dropped there, so nothing changes).
        let members = ast_rule_member_patterns(rule);
        let composite = members.len() > 1;
        let mut per_file_counts: HashMap<PathBuf, usize> = HashMap::new();
        let mut per_file_spans: HashMap<PathBuf, HashSet<(usize, usize)>> = HashMap::new();

        for member_pattern in members {
            let stats = if backend_name == "AstBackend" {
                if let Some(files) = lang_to_files.get(canonical_lang) {
                    backend.search_many_for_cli_with_stats(
                        &member_pattern,
                        canonical_lang,
                        files,
                    )?
                } else {
                    Default::default()
                }
            } else {
                let root_dir_str = orchestrator.root_dir.to_string_lossy().into_owned();
                backend.search_for_cli_with_stats(&member_pattern, canonical_lang, &root_dir_str)?
            };
            for path in stats.utf16_paths {
                let identity = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
                utf16_paths.entry(identity).or_insert(path);
            }
            for path in stats.oversized_paths {
                let normalized = fs::canonicalize(&path).unwrap_or(path);
                oversized_paths.insert(normalized);
            }

            for file_match in stats.matches {
                let AstCliFileMatches { file, matches } = file_match;
                if composite {
                    per_file_spans
                        .entry(file)
                        .or_default()
                        .extend(matches.into_iter().map(|m| (m.start_byte, m.end_byte)));
                } else {
                    *per_file_counts.entry(file).or_insert(0) += matches.len();
                }
            }
        }

        let (rule_matches_count, matched_files_count) = if composite {
            let matches: usize = per_file_spans.values().map(|spans| spans.len()).sum();
            (matches, per_file_spans.len())
        } else {
            (per_file_counts.values().sum(), per_file_counts.len())
        };

        total_matches += rule_matches_count;
        if rule_matches_count > 0 {
            matched_rules_count += 1;
        }

        writeln!(
            writer,
            "[scan] rule={} lang={} matches={} files={}",
            rule.id, canonical_lang, rule_matches_count, matched_files_count
        )?;
    }

    let oversized_files = oversized_paths.len();
    let oversized_warning = (oversized_files > 0).then(|| {
        let paths: Vec<PathBuf> = oversized_paths.into_iter().collect();
        crate::backend_ast::format_oversized_ast_warning(&paths)
    });
    if let Some(warning) = &oversized_warning {
        if let Some(err_writer) = warn_writer.as_mut() {
            writer.flush()?;
            writeln!(err_writer, "{warning}")?;
            err_writer.flush()?;
        }
    }

    let utf16_paths: Vec<PathBuf> = utf16_paths.into_values().collect();
    let utf16_warning = (!utf16_paths.is_empty())
        .then(|| crate::backend_ast::format_utf16_ast_warning(&utf16_paths));
    if let (Some(warning), Some(err_writer)) = (&utf16_warning, warn_writer) {
        writer.flush()?;
        writeln!(err_writer, "{warning}")?;
        err_writer.flush()?;
    }

    let backends_str = backends_used.into_iter().collect::<Vec<_>>().join(",");
    writeln!(
        writer,
        "Scan completed. rules={} matched_rules={} total_matches={} backends={}",
        data.rule_specs.len(),
        matched_rules_count,
        total_matches,
        if backends_str.is_empty() {
            "none".to_string()
        } else {
            backends_str
        }
    )?;

    Ok(AstScanOutcome {
        success: true,
        oversized_files,
        oversized_warning,
        utf16_warning,
    })
}

fn file_matches_language(path: &Path, lang: &str) -> bool {
    let extension = path
        .extension()
        .and_then(|ext| ext.to_str())
        .unwrap_or("")
        .to_lowercase();
    match lang.to_lowercase().as_str() {
        "python" => matches!(extension.as_str(), "py" | "py3" | "pyi" | "pyw" | "bzl"),
        "javascript" => matches!(extension.as_str(), "js" | "jsx" | "cjs" | "mjs"),
        "typescript" => matches!(extension.as_str(), "ts" | "tsx" | "cts" | "mts"),
        "tsx" => extension == "tsx",
        "rust" => extension == "rs",
        _ => false,
    }
}

pub fn handle_ast_test(config_path: Option<&str>) -> Result<()> {
    let orchestrator = AstWorkflowOrchestrator::new(config_path)?;
    let data = orchestrator.load_project_data()?;
    let backend = AstBackend::new();
    let mut stdout = std::io::stdout();
    if !execute_ast_test_core(&orchestrator, &data, &backend, &mut stdout)? {
        std::process::exit(1);
    }
    Ok(())
}

pub fn execute_ast_test_core(
    orchestrator: &AstWorkflowOrchestrator,
    data: &ProjectDataV6,
    backend: &AstBackend,
    writer: &mut dyn Write,
) -> Result<bool> {
    let mut total_cases = 0;
    let mut failures = Vec::new();
    let mut backends_used = BTreeSet::new();

    let backend_hints = data
        .orchestration_hints
        .get("backend_hints")
        .and_then(|v| v.as_object());
    let empty_rule_ids = workflow_rules::empty_rule_ids(&orchestrator.root_dir, data)?;

    let mut rule_case_groups: HashMap<(Vec<String>, String), Vec<BatchTestSnippet>> =
        HashMap::new();

    for test_file_entry in &data.test_data {
        let raw_test_file_path = test_file_entry
            .get("file")
            .and_then(|v| v.as_str())
            .unwrap_or("test");
        let test_file_path = crate::clean_windows_extended_path(Path::new(raw_test_file_path));
        let cases = test_file_entry.get("cases").and_then(|v| v.as_array());

        if let Some(cases) = cases {
            for case in cases {
                let case_id = case.get("id").and_then(|v| v.as_str()).unwrap_or("test");
                let linked_rule_id = case.get("ruleId").and_then(|v| v.as_str());

                let mut patterns = orchestrator.extract_rule_member_patterns_json(case);
                if patterns.is_none() {
                    if let Err(err) = workflow_rules::reject_constrained_rule_json(case, case_id) {
                        failures.push(format!("{}:{}: {}", test_file_path, case_id, err));
                        continue;
                    }
                    if case.get("rule").is_some_and(|v| !v.is_null())
                        || case.get("constraints").is_some_and(|v| !v.is_null())
                    {
                        failures.push(format!(
                            "{}:{}: Rule '{}' uses unsupported rule body",
                            test_file_path, case_id, case_id
                        ));
                        continue;
                    }
                }
                let case_lang = case
                    .get("language")
                    .and_then(|v| v.as_str())
                    .map(scaffold::canonicalize_ast_language)
                    .transpose()?;
                let fallback_lang = scaffold::canonicalize_ast_language(
                    data.project_cfg["language"].as_str().unwrap_or("python"),
                )?;
                let mut language = case_lang.unwrap_or(fallback_lang).to_string();

                if patterns.is_none() {
                    if let Some(rid) = linked_rule_id {
                        if let Some(rule) = data.rule_specs.iter().find(|r| r.id == rid) {
                            let members = ast_rule_member_patterns(rule);
                            if !members.is_empty() && members.iter().all(|m| !m.trim().is_empty()) {
                                patterns = Some(members);
                            }
                            language =
                                scaffold::canonicalize_ast_language(&rule.language)?.to_string();
                        }
                    }
                }

                if patterns.is_none() {
                    if let Some(rid) = linked_rule_id.filter(|rid| empty_rule_ids.contains(*rid)) {
                        failures.push(format!(
                            "{}:{}: rule {} has an empty pattern",
                            test_file_path, case_id, rid
                        ));
                        continue;
                    }
                }

                let patterns = match patterns {
                    Some(p) => p,
                    None => {
                        failures.push(format!(
                            "{}:{}: missing pattern or ruleId",
                            test_file_path, case_id
                        ));
                        continue;
                    }
                };

                let valid_snippets = match case.get("valid") {
                    Some(v) => orchestrator.normalize_string_list(Some(v)),
                    None => Vec::new(),
                };
                let invalid_snippets = match case.get("invalid") {
                    Some(v) => orchestrator.normalize_string_list(Some(v)),
                    None => Vec::new(),
                };

                if valid_snippets.is_empty() && invalid_snippets.is_empty() {
                    failures.push(format!(
                        "{}:{}: empty valid/invalid test lists",
                        test_file_path, case_id
                    ));
                    continue;
                }

                total_cases += valid_snippets.len() + invalid_snippets.len();

                let group = rule_case_groups.entry((patterns, language)).or_default();
                let case_key = format!("{}:{}", test_file_path, case_id);

                for snip in valid_snippets {
                    group.push(BatchTestSnippet {
                        case_key: case_key.clone(),
                        snippet: snip,
                        expected_match: false,
                    });
                }
                for snip in invalid_snippets {
                    group.push(BatchTestSnippet {
                        case_key: case_key.clone(),
                        snippet: snip,
                        expected_match: true,
                    });
                }
            }
        }
    }

    if total_cases == 0 && failures.is_empty() {
        writeln!(writer, "Error: No test cases found.")?;
        return Ok(false);
    }

    let session_temp = tempfile::Builder::new()
        .prefix(".tg_test_session_")
        .tempdir_in(&orchestrator.root_dir)?;

    for ((patterns, language), snippets) in rule_case_groups {
        let results =
            execute_batched_tests(backend, &session_temp, &patterns, &language, &snippets)?;
        for (snippet_info, has_match) in snippets.iter().zip(results) {
            if has_match != snippet_info.expected_match {
                let expectation = if snippet_info.expected_match {
                    "match"
                } else {
                    "no match"
                };
                let actual = if has_match { "match" } else { "no match" };
                failures.push(format!(
                    "{}: expected {}, got {} for snippet {:?}",
                    snippet_info.case_key, expectation, actual, snippet_info.snippet
                ));
            }
        }

        let backend_name = if let Some(hints) = backend_hints {
            data.rule_specs
                .iter()
                .find(|r| ast_rule_member_patterns(r) == patterns)
                .and_then(|r| hints.get(&r.id))
                .and_then(|v| v.as_str())
                .unwrap_or_else(|| {
                    if patterns.iter().any(|member| {
                        orchestrator.select_ast_backend_name_for_pattern(member)
                            == "AstGrepWrapperBackend"
                    }) {
                        "AstGrepWrapperBackend"
                    } else {
                        "AstBackend"
                    }
                })
        } else if patterns.iter().any(|member| {
            orchestrator.select_ast_backend_name_for_pattern(member) == "AstGrepWrapperBackend"
        }) {
            "AstGrepWrapperBackend"
        } else {
            "AstBackend"
        };
        backends_used.insert(backend_name.to_string());
    }

    let backends_str = backends_used.into_iter().collect::<Vec<_>>().join(",");
    writeln!(
        writer,
        "Testing AST rules using {} from {}...",
        if backends_str.is_empty() {
            "adaptive AST routing".to_string()
        } else {
            backends_str
        },
        crate::clean_windows_extended_path(&orchestrator.config_path)
    )?;

    if !failures.is_empty() {
        for fail in &failures {
            writeln!(writer, "[test] FAIL {}", fail)?;
        }
        writeln!(
            writer,
            "Rule tests failed. cases={} failures={}",
            total_cases,
            failures.len()
        )?;
        return Ok(false);
    }

    writeln!(writer, "All tests passed. cases={}", total_cases)?;
    Ok(true)
}

fn execute_batched_tests(
    backend: &AstBackend,
    temp_dir: &tempfile::TempDir,
    patterns: &[String],
    language: &str,
    snippets: &[BatchTestSnippet],
) -> Result<Vec<bool>> {
    let canonical = scaffold::canonicalize_ast_language(language)?;
    let mut combined = vec![false; snippets.len()];
    if !matches!(canonical, "python" | "javascript" | "typescript" | "rust") {
        let sources = snippets
            .iter()
            .map(|snippet| snippet.snippet.clone())
            .collect::<Vec<_>>();
        for pattern in patterns {
            let matched = scaffold::match_test_snippets(pattern, canonical, &sources)?;
            for (acc, m) in combined.iter_mut().zip(matched) {
                *acc |= m;
            }
        }
        return Ok(combined);
    }
    let suffix = match canonical {
        "python" => ".py",
        "javascript" => ".js",
        "typescript" => ".ts",
        "rust" => ".rs",
        _ => unreachable!(),
    };

    let mut snippet_paths = Vec::with_capacity(snippets.len());
    for (idx, snip) in snippets.iter().enumerate() {
        let path = temp_dir.path().join(format!("snip_{}{}", idx, suffix));
        fs::write(&path, &snip.snippet)?;
        snippet_paths.push(path);
    }

    for pattern in patterns {
        let file_matches = backend.search_many_for_cli(pattern, canonical, &snippet_paths)?;
        let matched_paths: HashSet<String> = file_matches
            .into_iter()
            .filter(|m| !m.matches.is_empty())
            .map(|m| m.file.to_string_lossy().to_string())
            .collect();

        for (acc, path) in combined.iter_mut().zip(&snippet_paths) {
            *acc |= matched_paths.contains(&path.to_string_lossy().to_string());
        }
    }

    Ok(combined)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AstNewKind {
    Project,
    Rule,
    Test,
    Util,
}

#[derive(Debug, Clone)]
struct AstNewRequest {
    kind: AstNewKind,
    name: Option<String>,
    lang: Option<String>,
    base_dir: PathBuf,
}

fn write_ast_project_scaffold(base_dir: &Path, lang: &str) -> Result<()> {
    let config_path = base_dir.join("sgconfig.yml");
    fs::create_dir_all(base_dir)?;
    scaffold::write_new_file(
        &config_path,
        format!("ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: {lang}\n").as_bytes(),
        "Config file",
    )?;

    let rules_dir = base_dir.join("rules");
    fs::create_dir_all(&rules_dir)?;
    scaffold::write_new_file(
        &rules_dir.join("sample-rule.yml"),
        format!("id: \"sample-rule\"\nlanguage: {lang}\nrule:\n  pattern: 'print($$$ARGS)'\n")
            .as_bytes(),
        "Rule file",
    )?;

    let tests_dir = base_dir.join("tests");
    fs::create_dir_all(&tests_dir)?;
    scaffold::write_new_file(
        &tests_dir.join("sample-test.yml"),
        b"id: \"sample-test\"\nruleId: \"sample-rule\"\nvalid:\n  - 'pass'\ninvalid:\n  - 'print(\"hello\")'\n",
        "Test file",
    )?;

    println!(
        "Initialized new structural search project in {:?}",
        config_path
    );
    Ok(())
}

pub fn handle_ast_new(args: Vec<String>) -> Result<()> {
    if args.iter().any(|arg| arg == "--help" || arg == "-h") {
        println!(
            "usage: tg new [project|rule|test|util] [NAME] [--lang LANG] [--base-dir DIR] [--yes]"
        );
        println!();
        println!("Create a new AST project configuration or named project/rule/test/util item.");
        return Ok(());
    }

    let request = new_args::parse_ast_new_args(&args)?;
    match request.kind {
        AstNewKind::Project => {
            let project_dir = match request.name.as_deref() {
                Some(name) => request.base_dir.join(name),
                None => request.base_dir,
            };
            write_ast_project_scaffold(&project_dir, request.lang.as_deref().unwrap_or("python"))
        }
        AstNewKind::Rule => {
            let name = request.name.as_deref().expect("validated rule name");
            scaffold::write_rule(
                &request.base_dir,
                name,
                request.lang.as_deref().unwrap_or("python"),
            )
        }
        AstNewKind::Test => {
            let name = request.name.as_deref().expect("validated test name");
            scaffold::write_test(&request.base_dir, name, request.lang.as_deref())
        }
        AstNewKind::Util => {
            let name = request.name.as_deref().expect("validated util name");
            let utils_dir = request.base_dir.join("utils");
            fs::create_dir_all(&utils_dir)?;
            let path = utils_dir.join(format!("{name}.yml"));
            scaffold::write_new_file(
                &path,
                format!("id: {}\npattern: ''\n", serde_json::to_string(name)?).as_bytes(),
                "Util file",
            )?;
            println!("Created util scaffold in {:?}", path);
            Ok(())
        }
    }
}

mod orchestrator;
use orchestrator::ast_rule_member_patterns;

pub fn handle_ast_worker_tcp(port: u16) -> Result<()> {
    use std::fmt::Write as _;
    use std::io::Read as _;
    use std::net::{TcpListener, TcpStream};

    let worker_root = fs::canonicalize(std::env::current_dir()?)?;
    let existing_metadata_path = worker_root
        .join(".tg_cache")
        .join("ast")
        .join("worker_port.txt");
    if let Ok(file) = crate::index_cache::open_confined_regular_file(&existing_metadata_path) {
        let mut bytes = Vec::new();
        if file.take(8 * 1024 + 1).read_to_end(&mut bytes).is_ok() && bytes.len() <= 8 * 1024 {
            if let Ok(existing) = serde_json::from_slice::<WorkerEndpointMetadata>(&bytes) {
                if Path::new(&existing.repo_root) == worker_root
                    && TcpStream::connect(("127.0.0.1", existing.port)).is_ok()
                {
                    anyhow::bail!(
                        "A resident AST worker is already running on port {} for this repository.",
                        existing.port
                    );
                }
            }
        }
    }

    let mut worker_token = String::with_capacity(64);
    for byte in crate::machine_key::random_bytes::<32>()? {
        write!(&mut worker_token, "{byte:02x}").expect("writing to String cannot fail");
    }

    let listener = TcpListener::bind(("127.0.0.1", port))?;
    let actual_port = listener.local_addr()?.port();
    println!("Resident AST worker listening on 127.0.0.1:{actual_port}");

    let metadata = WorkerEndpointMetadata {
        port: actual_port,
        token: worker_token.clone(),
        pid: std::process::id(),
        repo_root: worker_root.to_string_lossy().into_owned(),
    };
    let bytes = serde_json::to_vec(&metadata)?;
    let port_target = publish_worker_endpoint_metadata(&worker_root, &bytes)?;

    let mut worker = ResidentAstWorker::new();

    for stream in listener.incoming() {
        let mut stream = match stream {
            Ok(stream) => stream,
            Err(err) => {
                eprintln!("resident AST worker accept error: {err}");
                continue;
            }
        };
        if let Err(err) = stream.set_read_timeout(Some(std::time::Duration::from_secs(15))) {
            eprintln!("resident AST worker read-timeout setup error: {err}");
            continue;
        }
        if let Err(err) = stream.set_write_timeout(Some(std::time::Duration::from_secs(15))) {
            eprintln!("resident AST worker write-timeout setup error: {err}");
            continue;
        }
        match handle_worker_connection(&mut stream, &worker_root, &worker_token, &mut worker) {
            Ok(true) => {
                if let Err(err) = port_target.remove_file() {
                    eprintln!("resident AST worker metadata cleanup error: {err}");
                }
                break;
            }
            Ok(false) => {}
            Err(err) => eprintln!("resident AST worker client error: {err:#}"),
        }
    }

    Ok(())
}

fn publish_worker_endpoint_metadata(
    worker_root: &Path,
    bytes: &[u8],
) -> Result<crate::safe_write::AnchoredTarget> {
    let ast_dir = crate::safe_write::AnchoredDirectory::open(worker_root)?
        .open_or_create_child(std::ffi::OsStr::new(".tg_cache"))?
        .open_or_create_child(std::ffi::OsStr::new("ast"))?;
    let target = ast_dir.target(std::ffi::OsStr::new("worker_port.txt"))?;
    target
        .publish_atomic_owner_only(bytes)
        .map_err(|failure| failure.error)?;
    Ok(target)
}

const MAX_WORKER_REQUEST_BYTES: usize = 64 * 1024;
const WORKER_FRAME_READ_DEADLINE: std::time::Duration = std::time::Duration::from_secs(15);
pub(super) const YAML_MERGE_MAX_DEPTH: usize = 64;
const YAML_MERGE_MAX_NODES: usize = 100_000;

/// Recursively expands YAML `<<` merge keys (including chained `<<: *mid` where `mid` has
/// `<<: *base` and sequence merges `<<: [*a, *b]`), failing closed on depth/node-limit
/// overflow or non-mapping merge elements.
pub(super) fn apply_yaml_merges_deep(
    value: &mut serde_yaml::Value,
    max_depth: usize,
) -> Result<()> {
    let mut node_budget = YAML_MERGE_MAX_NODES;
    apply_yaml_merges_deep_inner(value, 0, max_depth, &mut node_budget)
}

fn apply_yaml_merges_deep_inner(
    value: &mut serde_yaml::Value,
    depth: usize,
    max_depth: usize,
    node_budget: &mut usize,
) -> Result<()> {
    if depth > max_depth {
        anyhow::bail!("YAML merge nesting exceeded maximum depth ({max_depth})");
    }
    if *node_budget == 0 {
        anyhow::bail!("YAML merge expansion exceeded node limit");
    }
    *node_budget -= 1;

    match value {
        serde_yaml::Value::Sequence(seq) => {
            for elem in seq.iter_mut() {
                apply_yaml_merges_deep_inner(elem, depth + 1, max_depth, node_budget)?;
            }
        }
        serde_yaml::Value::Mapping(map) => {
            let merge_val = map.remove(serde_yaml::Value::String("<<".to_string()));
            for (_, v) in map.iter_mut() {
                apply_yaml_merges_deep_inner(v, depth + 1, max_depth, node_budget)?;
            }
            if let Some(mut merge_val) = merge_val {
                match merge_val {
                    serde_yaml::Value::Mapping(_) => {
                        apply_yaml_merges_deep_inner(
                            &mut merge_val,
                            depth + 1,
                            max_depth,
                            node_budget,
                        )?;
                        if let serde_yaml::Value::Mapping(merged_map) = merge_val {
                            for (k, v) in merged_map {
                                if !map.contains_key(&k) {
                                    map.insert(k, v);
                                }
                            }
                        }
                    }
                    serde_yaml::Value::Sequence(seq) => {
                        for mut elem in seq {
                            if !elem.is_mapping() {
                                anyhow::bail!("YAML merge sequence element must be a mapping");
                            }
                            apply_yaml_merges_deep_inner(
                                &mut elem,
                                depth + 1,
                                max_depth,
                                node_budget,
                            )?;
                            if let serde_yaml::Value::Mapping(merged_map) = elem {
                                for (k, v) in merged_map {
                                    if !map.contains_key(&k) {
                                        map.insert(k, v);
                                    }
                                }
                            }
                        }
                    }
                    _ => anyhow::bail!(
                        "YAML merge key '<<' must be a mapping or sequence of mappings"
                    ),
                }
            }
        }
        serde_yaml::Value::Tagged(tagged) => {
            apply_yaml_merges_deep_inner(&mut tagged.value, depth + 1, max_depth, node_budget)?;
        }
        _ => {}
    }
    Ok(())
}

pub(super) fn parse_config_yaml(
    content: &str,
    canonical_config_path: String,
    config_sha256: String,
) -> Result<(AstProjectConfig, String, String)> {
    let mut value: serde_yaml::Value =
        serde_yaml::from_str(content).context("Failed to parse sgconfig.yml")?;
    apply_yaml_merges_deep(&mut value, YAML_MERGE_MAX_DEPTH)
        .context("Failed to parse sgconfig.yml")?;
    let mut config: AstProjectConfig =
        serde_yaml::from_value(value).context("Failed to parse sgconfig.yml")?;
    config.language = scaffold::canonicalize_ast_language(&config.language)?.to_string();
    Ok((config, canonical_config_path, config_sha256))
}

fn write_worker_response(stream: &mut std::net::TcpStream, response: &SessionResponse) {
    let _ = serde_json::to_writer(&mut *stream, response);
    let _ = writeln!(stream);
}

fn confine_session_request(request: SessionRequest, worker_root: &Path) -> Result<SessionRequest> {
    use crate::editor_plane::confine_worker_path;
    Ok(match request {
        SessionRequest::Scan { config_path } => SessionRequest::Scan {
            config_path: config_path
                .map(|path| confine_worker_path(worker_root, &path))
                .transpose()?
                .map(|path| path.to_string_lossy().into_owned()),
        },
        SessionRequest::Test { config_path } => SessionRequest::Test {
            config_path: config_path
                .map(|path| confine_worker_path(worker_root, &path))
                .transpose()?
                .map(|path| path.to_string_lossy().into_owned()),
        },
        SessionRequest::Defs {
            path,
            symbol,
            provider,
        } => SessionRequest::Defs {
            path: confine_worker_path(worker_root, &path)?
                .to_string_lossy()
                .into_owned(),
            symbol,
            provider,
        },
        SessionRequest::Refs {
            path,
            symbol,
            provider,
        } => SessionRequest::Refs {
            path: confine_worker_path(worker_root, &path)?
                .to_string_lossy()
                .into_owned(),
            symbol,
            provider,
        },
        SessionRequest::Context { path, query } => SessionRequest::Context {
            path: confine_worker_path(worker_root, &path)?
                .to_string_lossy()
                .into_owned(),
            query,
        },
        SessionRequest::Stop => SessionRequest::Stop,
    })
}

fn dispatch_editor_worker_request<F>(
    stream: &mut std::net::TcpStream,
    worker_root: &Path,
    worker: &mut ResidentAstWorker,
    target: &Path,
    run: F,
) where
    F: FnOnce(&ProjectDataV6, &AstBackend, &mut std::net::TcpStream) -> Result<()>,
{
    let opened = crate::editor_plane::open_worker_target_config_handle(worker_root, target)
        .and_then(|(config_root, config_path, file, dir)| {
            worker.ensure_project_with_opened_config(config_root, config_path, file, dir)
        });
    if let Err(err) = opened {
        write_worker_response(
            stream,
            &SessionResponse::status(false, Some(err.to_string())),
        );
    } else {
        write_worker_response(stream, &SessionResponse::status(true, None));
        if let Err(err) = run(worker.data.as_ref().unwrap(), &worker.backend, stream) {
            let _ = writeln!(stream, "Error: {}", err);
        }
    }
}

fn handle_worker_connection(
    mut stream: &mut std::net::TcpStream,
    worker_root: &Path,
    worker_token: &str,
    worker: &mut ResidentAstWorker,
) -> Result<bool> {
    use subtle::ConstantTimeEq;

    let line = match read_worker_request_frame(stream, WORKER_FRAME_READ_DEADLINE) {
        Ok(line) => line,
        Err(err) => {
            write_worker_response(
                stream,
                &SessionResponse::status(false, Some(format!("invalid request frame: {err}"))),
            );
            return Ok(false);
        }
    };

    let value: serde_json::Value = match serde_json::from_str(&line) {
        Ok(value) => value,
        Err(err) => {
            write_worker_response(
                stream,
                &SessionResponse::status(false, Some(format!("invalid request: {err}"))),
            );
            return Ok(false);
        }
    };
    let supplied_token = value
        .get("token")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("");
    if !bool::from(supplied_token.as_bytes().ct_eq(worker_token.as_bytes())) {
        write_worker_response(
            stream,
            &SessionResponse::status(false, Some("unauthorized".into())),
        );
        return Ok(false);
    }

    let envelope: AuthenticatedSessionRequest = match serde_json::from_value(value) {
        Ok(envelope) => envelope,
        Err(err) => {
            write_worker_response(
                stream,
                &SessionResponse::status(false, Some(format!("invalid request: {err}"))),
            );
            return Ok(false);
        }
    };
    // Stop is honoured for any version; everything else would be answered with other semantics.
    if !matches!(envelope.request, SessionRequest::Stop)
        && envelope.version.as_deref() != Some(WORKER_VERSION)
    {
        write_worker_response(
            stream,
            &SessionResponse::status(false, Some("worker version mismatch".into())),
        );
        return Ok(false);
    }
    let request = match confine_session_request(envelope.request, worker_root) {
        Ok(request) => request,
        Err(err) => {
            write_worker_response(
                stream,
                &SessionResponse::status(false, Some(err.to_string())),
            );
            return Ok(false);
        }
    };

    match request {
        SessionRequest::Scan { config_path } => {
            let opened =
                crate::editor_plane::open_worker_config_handle(worker_root, config_path.as_deref())
                    .and_then(|(config_root, cfg_path, file, dir)| {
                        worker.ensure_project_with_opened_config(config_root, cfg_path, file, dir)
                    });
            if let Err(err) = opened {
                let resp = SessionResponse::status(false, Some(err.to_string()));
                let _ = serde_json::to_writer(&mut stream, &resp);
                let _ = writeln!(&mut stream);
            } else {
                let mut output = Vec::new();
                let outcome = match execute_ast_scan_core_with_stats(
                    worker.orchestrator.as_ref().unwrap(),
                    worker.data.as_ref().unwrap(),
                    &worker.backend,
                    &worker.lang_to_files,
                    &mut output,
                ) {
                    Ok(outcome) => outcome,
                    Err(err) => {
                        let _ = writeln!(&mut output, "Error: {}", err);
                        AstScanOutcome {
                            success: false,
                            ..Default::default()
                        }
                    }
                };

                let resp = SessionResponse {
                    version: Some(WORKER_VERSION.to_string()),
                    success: outcome.success,
                    error: None,
                    body_len: Some(output.len()),
                    oversized_files: (outcome.oversized_files > 0)
                        .then_some(outcome.oversized_files),
                    oversized_warning: outcome.oversized_warning,
                    utf16_warning: outcome.utf16_warning,
                };
                let _ = serde_json::to_writer(&mut stream, &resp);
                let _ = writeln!(&mut stream);
                let _ = stream.write_all(&output);
            }
        }
        SessionRequest::Test { config_path } => {
            let opened =
                crate::editor_plane::open_worker_config_handle(worker_root, config_path.as_deref())
                    .and_then(|(config_root, cfg_path, file, dir)| {
                        worker.ensure_project_with_opened_config(config_root, cfg_path, file, dir)
                    });
            if let Err(err) = opened {
                let resp = SessionResponse::status(false, Some(err.to_string()));
                let _ = serde_json::to_writer(&mut stream, &resp);
                let _ = writeln!(&mut stream);
            } else {
                let mut output = Vec::new();
                let success = match execute_ast_test_core(
                    worker.orchestrator.as_ref().unwrap(),
                    worker.data.as_ref().unwrap(),
                    &worker.backend,
                    &mut output,
                ) {
                    Ok(s) => s,
                    Err(err) => {
                        let _ = writeln!(&mut output, "Error: {}", err);
                        false
                    }
                };

                let resp = SessionResponse {
                    version: Some(WORKER_VERSION.to_string()),
                    success,
                    error: None,
                    body_len: Some(output.len()),
                    oversized_files: None,
                    oversized_warning: None,
                    utf16_warning: None,
                };
                let _ = serde_json::to_writer(&mut stream, &resp);
                let _ = writeln!(&mut stream);
                let _ = stream.write_all(&output);
            }
        }
        SessionRequest::Defs {
            path,
            symbol,
            provider: _provider,
        } => {
            let p = PathBuf::from(path);
            dispatch_editor_worker_request(
                stream,
                worker_root,
                worker,
                &p,
                |data, backend, out| {
                    crate::editor_plane::execute_defs_core(&p, &symbol, data, backend, true, out)
                },
            );
        }
        SessionRequest::Refs {
            path,
            symbol,
            provider: _provider,
        } => {
            let p = PathBuf::from(path);
            dispatch_editor_worker_request(
                stream,
                worker_root,
                worker,
                &p,
                |data, backend, out| {
                    crate::editor_plane::execute_refs_core(&p, &symbol, data, backend, true, out)
                },
            );
        }
        SessionRequest::Context { path, query } => {
            let p = PathBuf::from(path);
            dispatch_editor_worker_request(
                stream,
                worker_root,
                worker,
                &p,
                |data, backend, out| {
                    crate::editor_plane::execute_context_core(&p, &query, data, backend, true, out)
                },
            );
        }
        SessionRequest::Stop => {
            // No `version` field: an older client rejects fields it does not know.
            let resp = SessionResponse {
                version: None,
                ..SessionResponse::status(true, None)
            };
            let _ = serde_json::to_writer(&mut stream, &resp);
            let _ = writeln!(&mut stream);
            let _ = writeln!(&mut stream, "Stopping");
            let _ = stream.flush();
            return Ok(true);
        }
    }
    let _ = stream.flush();
    Ok(false)
}

fn read_worker_request_frame(
    stream: &mut std::net::TcpStream,
    timeout: std::time::Duration,
) -> std::io::Result<String> {
    use std::io::Read;

    let deadline = std::time::Instant::now() + timeout;
    let mut frame = Vec::with_capacity(1024);
    loop {
        let now = std::time::Instant::now();
        if now >= deadline {
            return Err(std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "worker request frame deadline exceeded",
            ));
        }
        stream.set_read_timeout(Some(deadline.saturating_duration_since(now)))?;

        let remaining = MAX_WORKER_REQUEST_BYTES + 1 - frame.len();
        let mut buffer = [0u8; 4096];
        let read_limit = remaining.min(buffer.len());
        let bytes_read = stream.read(&mut buffer[..read_limit])?;
        if bytes_read == 0 {
            return Err(std::io::Error::new(
                std::io::ErrorKind::UnexpectedEof,
                "worker request frame ended before newline",
            ));
        }
        if let Some(newline) = buffer[..bytes_read].iter().position(|byte| *byte == b'\n') {
            frame.extend_from_slice(&buffer[..=newline]);
            if frame.len() > MAX_WORKER_REQUEST_BYTES {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "worker request frame exceeds size limit",
                ));
            }
            return String::from_utf8(frame)
                .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidData, error));
        }
        frame.extend_from_slice(&buffer[..bytes_read]);
        if frame.len() > MAX_WORKER_REQUEST_BYTES {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "worker request frame exceeds size limit",
            ));
        }
    }
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod c16_tests;

#[cfg(test)]
mod cycle9_worker_tests;
