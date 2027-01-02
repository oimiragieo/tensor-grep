#![allow(unused_imports)]
use super::*;

pub(super) fn build_match<'tree>(
    file: &Path,
    source: &str,
    line_starts: &[usize],
    matched: NodeMatch<'tree, ast_grep_core::tree_sitter::StrDoc<SupportLang>>,
) -> AstMatch {
    let byte_range = matched.range();
    let matched_text = matched.text().to_string();
    let file_path = file.to_path_buf();
    let meta_variables = extract_structured_meta_variables(matched.get_env());
    let candidate = EditCandidate {
        file: file_path.clone(),
        byte_range: byte_range.clone(),
        metavar_env: extract_metavar_env(source, matched.get_env()),
    };

    AstMatch {
        file: file_path,
        line: line_number_for_byte(line_starts, byte_range.start),
        matched_text,
        candidate,
        meta_variables,
    }
}

pub(super) fn compile_ast_pattern(
    pattern: &str,
    language: SupportLang,
) -> Result<CompiledAstPattern> {
    let compiled_pattern = match Pattern::try_new(pattern, language) {
        Ok(compiled_pattern) if !compiled_pattern.has_error() => compiled_pattern,
        Ok(compiled_pattern) => {
            build_js_ts_method_contextual_pattern(pattern, language).unwrap_or(compiled_pattern)
        }
        Err(err) => match build_js_ts_method_contextual_pattern(pattern, language) {
            Some(ctx) => ctx,
            None => match compile_tsx_fallback_only(pattern, language) {
                Some(tsx) => return Ok(tsx_only_compiled_pattern(tsx)),
                None => return Err(anyhow::anyhow!("Invalid pattern: {err}")),
            },
        },
    };
    let fallback = build_rust_function_signature_fallback(pattern, language);
    if compiled_pattern.has_error() {
        if let Some(tsx) = compile_tsx_fallback_only(pattern, language) {
            return Ok(tsx_only_compiled_pattern(tsx));
        }
        if fallback.is_none() {
            anyhow::bail!("Invalid pattern: parse error");
        }
    }
    let tsx_pattern = compile_tsx_pattern_if_applicable(pattern, language);
    Ok(CompiledAstPattern {
        pattern: compiled_pattern,
        tsx_pattern,
        tsx_only: false,
        rust_function_signature_fallback: fallback,
    })
}

pub(super) fn build_js_ts_method_contextual_pattern(
    pattern: &str,
    language: SupportLang,
) -> Option<Pattern> {
    if !matches!(language, SupportLang::JavaScript | SupportLang::TypeScript) {
        return None;
    }

    let trimmed = pattern.trim();
    if trimmed.is_empty()
        || trimmed.starts_with("class ")
        || trimmed.starts_with("function ")
        || !trimmed.contains('(')
        || !trimmed.contains('{')
        || !trimmed.contains('}')
    {
        return None;
    }

    let contextual_source = format!("class __TgContext {{\n  {trimmed}\n}}");
    match Pattern::contextual(&contextual_source, "method_definition", language) {
        Ok(contextual_pattern) if !contextual_pattern.has_error() => Some(contextual_pattern),
        _ => None,
    }
}

pub(super) fn build_rust_function_signature_fallback(
    pattern: &str,
    language: SupportLang,
) -> Option<RustFunctionSignatureFallback> {
    if language != SupportLang::Rust {
        return None;
    }

    let trimmed = pattern.trim();
    if trimmed.contains('{')
        || trimmed.contains('}')
        || trimmed.contains("->")
        || trimmed.contains("where")
        || trimmed.contains('<')
        || trimmed.contains(';')
    {
        return None;
    }

    let (visibility, remainder) = if let Some(rest) = trimmed.strip_prefix("pub ") {
        (Some(String::from("pub")), rest.trim_start())
    } else {
        (None, trimmed)
    };

    let remainder = remainder.strip_prefix("fn ")?;
    let remainder = remainder.trim_end();
    let open_paren = remainder.find('(')?;
    if !remainder.ends_with(')') {
        return None;
    }

    let name = remainder[..open_paren].trim();
    if name.is_empty() {
        return None;
    }
    let params = &remainder[open_paren + 1..remainder.len() - 1];

    let name_pattern = match Pattern::try_new(name, language) {
        Ok(p) => p,
        Err(_) => return None,
    };
    let raw_params = params.trim().to_string();
    let parameters_pattern = if raw_params == "$$$ARGS" || raw_params.is_empty() {
        None
    } else {
        match Pattern::contextual(
            &format!("fn placeholder({params}) {{}}"),
            "parameters",
            language,
        ) {
            Ok(p) => Some(p),
            Err(_) => return None,
        }
    };

    Some(RustFunctionSignatureFallback {
        visibility,
        name_pattern,
        parameters_pattern,
        raw_params,
    })
}

pub(super) fn merge_metavar_env(
    target: &mut HashMap<String, String>,
    additions: HashMap<String, String>,
) {
    for (name, value) in additions {
        target.insert(name, value);
    }
}

pub(super) fn collect_rust_function_signature_matches(
    fallback: &RustFunctionSignatureFallback,
    root: Node<'_, ast_grep_core::tree_sitter::StrDoc<SupportLang>>,
    file: &Path,
    source: &str,
    line_starts: &[usize],
) -> Vec<AstMatch> {
    let file_path = file.to_path_buf();
    let mut matches = Vec::new();

    for node in root.dfs() {
        if node.kind().as_ref() != "function_item" {
            continue;
        }

        if let Some(expected_visibility) = fallback.visibility.as_deref() {
            let Some(visibility_node) = node.field("visibility_modifier") else {
                continue;
            };
            if visibility_node.text() != expected_visibility {
                continue;
            }
        }

        let Some(name_node) = node.field("name") else {
            continue;
        };
        let Some(name_match) = name_node.find(fallback.name_pattern.clone()) else {
            continue;
        };

        let Some(parameters_node) = node.field("parameters") else {
            continue;
        };

        let mut metavar_env = extract_metavar_env(source, name_match.get_env());
        let mut meta_variables = extract_structured_meta_variables(name_match.get_env());

        if let Some(parameters_pattern) = &fallback.parameters_pattern {
            let Some(parameters_match) = parameters_node.find(parameters_pattern.clone()) else {
                continue;
            };
            merge_metavar_env(
                &mut metavar_env,
                extract_metavar_env(source, parameters_match.get_env()),
            );
            merge_structured_meta_variables(
                &mut meta_variables,
                extract_structured_meta_variables(parameters_match.get_env()),
            );
        } else if fallback.raw_params == "$$$ARGS" {
            let text = parameters_node.text();
            let mut inner = text.trim();
            if inner.starts_with('(') && inner.ends_with(')') {
                inner = &inner[1..inner.len() - 1];
            }
            metavar_env.insert("ARGS".to_string(), inner.to_string());
            let parameter_range = parameters_node.range();
            if parameter_range.end > parameter_range.start + 1 && !inner.is_empty() {
                meta_variables.multi.insert(
                    "ARGS".to_string(),
                    vec![AstMetaVariableCapture {
                        text: inner.to_string(),
                        byte_range: (parameter_range.start + 1)..(parameter_range.end - 1),
                    }],
                );
            }
        } else if fallback.raw_params.is_empty() {
            let text = parameters_node.text();
            let inner = text.trim();
            if inner != "()" {
                continue;
            }
        }

        let byte_range = node.range();
        matches.push(AstMatch {
            file: file_path.clone(),
            line: line_number_for_byte(line_starts, byte_range.start),
            matched_text: node.text().to_string(),
            candidate: EditCandidate {
                file: file_path.clone(),
                byte_range,
                metavar_env,
            },
            meta_variables,
        });
    }

    matches
}

pub(super) fn common_ancestor_dir(files: &[PathBuf]) -> PathBuf {
    let Some(first) = files.first() else {
        return PathBuf::from(".");
    };
    let mut ancestor = first
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."))
        .to_path_buf();
    for file in &files[1..] {
        let parent = file
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        while !parent.starts_with(&ancestor) {
            if !ancestor.pop() {
                return PathBuf::from(".");
            }
        }
    }
    if ancestor.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        ancestor
    }
}

pub(super) fn search_path_with_prefilter_stats(
    pattern: &CompiledAstPattern,
    lang: SupportLang,
    path: &Path,
    prefilter_enabled: bool,
) -> Result<AstSearchStats<AstMatch>> {
    let prefilter_literal = prefilter_enabled
        .then(|| extract_prefilter_literal(&pattern.pattern))
        .flatten();
    // MCP file-root rewrites use one retained target. Avoid path-based `exists`/`is_file`
    // probes here: a replacement directory at the original spelling must never turn the
    // single-file operation into an unanchored recursive walk.
    if crate::safe_write::mcp_primary_target_for(path).is_some() {
        let (matches, oversized) = AstBackend::search_file_static_with_status(
            pattern,
            lang,
            prefilter_literal.as_deref(),
            path,
        )?;
        let oversized_paths = if oversized {
            vec![path.to_path_buf()]
        } else {
            Vec::new()
        };
        return Ok(AstSearchStats {
            matches,
            oversized_files: oversized_paths.len(),
            oversized_paths,
        });
    }
    if !path.exists() {
        anyhow::bail!("Path not found: {}", path.display());
    }

    if path.is_file() {
        let (matches, oversized) = AstBackend::search_file_static_with_status(
            pattern,
            lang,
            prefilter_literal.as_deref(),
            path,
        )?;
        let oversized_paths = if oversized {
            vec![path.to_path_buf()]
        } else {
            Vec::new()
        };
        return Ok(AstSearchStats {
            matches,
            oversized_files: oversized_paths.len(),
            oversized_paths,
        });
    }

    let mut files = collect_ast_search_files(path, lang)?;
    if prefilter_enabled {
        let query_bits = crate::structural_index::extract_pattern_query_bits(
            &pattern.pattern,
            lang,
            pattern.rust_function_signature_fallback.is_some(),
        );
        let (filtered, _stats) =
            crate::structural_index::filter_candidates_with_stats(path, lang, &files, query_bits);
        files = filtered;
    }
    let per_file_matches: Result<Vec<(Vec<AstMatch>, bool)>> = files
        .par_iter()
        .map(|file| {
            AstBackend::search_file_static_with_status(
                pattern,
                lang,
                prefilter_literal.as_deref(),
                file,
            )
        })
        .collect();

    let mut matches = Vec::new();
    let mut oversized_paths = Vec::new();
    for (file, (file_matches, oversized)) in files.into_iter().zip(per_file_matches?) {
        if oversized {
            oversized_paths.push(file);
        }
        matches.extend(file_matches);
    }
    Ok(AstSearchStats {
        matches,
        oversized_files: oversized_paths.len(),
        oversized_paths,
    })
}

pub(super) fn search_path_for_cli_stats(
    pattern: &CompiledAstPattern,
    lang: SupportLang,
    path: &Path,
    prefilter_enabled: bool,
) -> Result<AstSearchStats<AstCliFileMatches>> {
    if !path.exists() {
        anyhow::bail!("Path not found: {}", path.display());
    }

    let prefilter_literal = prefilter_enabled
        .then(|| extract_prefilter_literal(&pattern.pattern))
        .flatten();

    if path.is_file() {
        let (matches, oversized) = AstBackend::search_file_for_cli_static_with_status(
            pattern,
            lang,
            prefilter_literal.as_deref(),
            path,
        )?;
        let oversized_paths = if oversized {
            vec![path.to_path_buf()]
        } else {
            Vec::new()
        };
        return Ok(AstSearchStats {
            matches: if matches.is_empty() {
                Vec::new()
            } else {
                vec![AstCliFileMatches {
                    file: path.to_path_buf(),
                    matches,
                }]
            },
            oversized_files: oversized_paths.len(),
            oversized_paths,
        });
    }

    let mut files = collect_ast_search_files(path, lang)?;
    if prefilter_enabled {
        let query_bits = crate::structural_index::extract_pattern_query_bits(
            &pattern.pattern,
            lang,
            pattern.rust_function_signature_fallback.is_some(),
        );
        let (filtered, _stats) =
            crate::structural_index::filter_candidates_with_stats(path, lang, &files, query_bits);
        files = filtered;
    }
    let per_file_matches: Result<Vec<(Vec<AstCliMatch>, bool)>> = files
        .par_iter()
        .map(|file| {
            AstBackend::search_file_for_cli_static_with_status(
                pattern,
                lang,
                prefilter_literal.as_deref(),
                file,
            )
        })
        .collect();

    let mut out = Vec::new();
    let mut oversized_paths = Vec::new();
    for (file, (matches, oversized)) in files.into_iter().zip(per_file_matches?) {
        if oversized {
            oversized_paths.push(file.clone());
        }
        if !matches.is_empty() {
            out.push(AstCliFileMatches { file, matches });
        }
    }
    Ok(AstSearchStats {
        matches: out,
        oversized_files: oversized_paths.len(),
        oversized_paths,
    })
}

/// Collects AST candidate files with ignore/type filters before parallel parsing.
pub(super) fn collect_ast_search_files(path: &Path, lang: SupportLang) -> Result<Vec<PathBuf>> {
    if !path.exists() {
        anyhow::bail!("Path not found: {}", path.display());
    }

    if path.is_file() {
        return Ok(vec![path.to_path_buf()]);
    }

    collect_ast_search_files_from_iter(build_ast_search_walk_builder(path, lang)?.build())
}

pub(super) fn collect_ast_search_files_from_iter<I>(entries: I) -> Result<Vec<PathBuf>>
where
    I: IntoIterator<Item = std::result::Result<ignore::DirEntry, ignore::Error>>,
{
    collect_walk_entries(entries, "Failed to traverse AST search directory", |_| true)
}

fn collect_walk_entries<I, F>(entries: I, context: &str, mut include: F) -> Result<Vec<PathBuf>>
where
    I: IntoIterator<Item = std::result::Result<ignore::DirEntry, ignore::Error>>,
    F: FnMut(&Path) -> bool,
{
    let mut files = Vec::new();
    for entry_res in entries {
        let entry = entry_res.with_context(|| context.to_string())?;
        if entry.file_type().is_some_and(|kind| kind.is_file()) {
            let path = entry.into_path();
            if include(&path) {
                files.push(path);
            }
        }
    }
    files.sort_unstable();
    Ok(files)
}

pub(super) fn build_ast_search_walk_builder(path: &Path, lang: SupportLang) -> Result<WalkBuilder> {
    let mut builder = WalkBuilder::new(path);
    builder.hidden(true);
    builder.git_ignore(true);
    builder.threads(ast_search_walk_threads());
    builder.types(build_ast_search_types(lang)?);

    crate::root_ignore::attach_root_ignore_filter(&mut builder, path, false, false, false, false);

    Ok(builder)
}

pub(super) fn ast_language_type_spec(
    lang: SupportLang,
) -> Result<(&'static str, &'static [&'static str])> {
    match lang {
        SupportLang::Python => Ok(("tgpythonast", &["py", "py3", "pyi", "pyw", "bzl"])),
        SupportLang::JavaScript => Ok(("tgjavascriptast", &["js", "jsx", "cjs", "mjs"])),
        SupportLang::TypeScript => Ok(("tgtypescriptast", &["ts", "tsx", "cts", "mts"])),
        SupportLang::Tsx => Ok(("tgtsxast", &["tsx"])),
        SupportLang::Rust => Ok(("tgrustast", &["rs"])),
        _ => anyhow::bail!("Unsupported language type filter"),
    }
}

pub(super) fn build_ast_search_types(lang: SupportLang) -> Result<Types> {
    let mut builder = TypesBuilder::new();
    let (type_name, extensions) = ast_language_type_spec(lang)?;

    for ext in extensions {
        let mut glob = String::from("*.");
        for ch in ext.chars() {
            if ch.is_ascii_alphabetic() {
                glob.push('[');
                glob.push(ch.to_ascii_lowercase());
                glob.push(ch.to_ascii_uppercase());
                glob.push(']');
            } else {
                glob.push(ch);
            }
        }
        builder
            .add(type_name, &glob)
            .with_context(|| format!("failed to register AST file type glob '{glob}'"))?;
    }
    builder.select(type_name);
    builder
        .build()
        .context("failed to build AST file type filter")
}

pub(super) fn ast_search_walk_threads() -> usize {
    std::thread::available_parallelism()
        .map(|count| count.get().min(12))
        .unwrap_or(1)
}

pub(super) fn extract_prefilter_literal(pattern: &Pattern) -> Option<String> {
    let fixed = pattern.fixed_string();
    let candidate = fixed.trim();
    if candidate.is_empty() {
        return None;
    }
    if !candidate
        .chars()
        .any(|ch| ch.is_alphanumeric() || ch == '_')
    {
        return None;
    }
    Some(candidate.to_string())
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AstSourceLoad {
    Loaded(String),
    SkippedEmptyOrBinary,
    Oversized,
}

pub fn load_search_source_status(file: &Path) -> Result<AstSourceLoad> {
    load_search_source_status_with_limit(file, MAX_REWRITE_FILE_BYTES)
}

pub fn load_search_source_status_with_limit(file: &Path, max_bytes: u64) -> Result<AstSourceLoad> {
    let target = crate::safe_write::open_target_or_mcp_primary(file)
        .with_context(|| format!("failed to anchor source file {}", file.display()))?;
    // Reading through a second hard link changes nothing; writes refuse it in `safe_write`.
    if crate::safe_write::mcp_primary_target_for(file).is_some() {
        target.require_single_link()?;
    }
    if target.metadata()?.len() > max_bytes {
        return Ok(AstSourceLoad::Oversized);
    }
    let bytes = match target.read_bounded(max_bytes) {
        Ok(bytes) => bytes,
        Err(err) if err.to_string().contains("-byte read limit:") => {
            return Ok(AstSourceLoad::Oversized);
        }
        Err(err) => {
            return Err(err)
                .with_context(|| format!("failed to read source file {}", file.display()));
        }
    };
    if bytes.is_empty() || has_binary_bytes(&bytes) {
        return Ok(AstSourceLoad::SkippedEmptyOrBinary);
    }
    let source = String::from_utf8(bytes)
        .map_err(|e| anyhow::anyhow!("invalid UTF-8 in {}: {e}", file.display()))?;
    Ok(AstSourceLoad::Loaded(source))
}

#[cfg(test)]
pub(super) fn load_search_source(file: &Path) -> Result<Option<String>> {
    match load_search_source_status(file)? {
        AstSourceLoad::Loaded(source) => Ok(Some(source)),
        AstSourceLoad::SkippedEmptyOrBinary | AstSourceLoad::Oversized => Ok(None),
    }
}

pub(super) fn has_binary_bytes(bytes: &[u8]) -> bool {
    bytes[..bytes.len().min(BINARY_SCAN_BYTES)].contains(&0)
}

pub fn resolve_language(lang: &str) -> Result<SupportLang> {
    let language = lang
        .parse::<SupportLang>()
        .map_err(|_| anyhow::anyhow!("Unsupported language: {lang}"))?;

    match language {
        SupportLang::Python
        | SupportLang::JavaScript
        | SupportLang::TypeScript
        | SupportLang::Tsx
        | SupportLang::Rust => Ok(language),
        _ => anyhow::bail!("Unsupported language: {lang}"),
    }
}

pub(crate) fn collect_source_files(path: &Path, lang: SupportLang) -> Result<Vec<PathBuf>> {
    // An MCP file-root rewrite has one retained AnchoredTarget. Never let a replacement
    // directory at the same spelling fall through into a recursive WalkBuilder traversal.
    if crate::safe_write::mcp_primary_target_for(path).is_some() {
        return Ok(vec![path.to_path_buf()]);
    }
    if !path.exists() {
        anyhow::bail!("Path not found: {}", path.display());
    }

    if path.is_file() {
        return Ok(vec![path.to_path_buf()]);
    }

    let walker = build_ast_search_walk_builder(path, lang)?.build();
    collect_source_files_from_iter(walker, lang)
}

pub(super) fn collect_source_files_from_iter<I>(
    entries: I,
    lang: SupportLang,
) -> Result<Vec<PathBuf>>
where
    I: IntoIterator<Item = std::result::Result<ignore::DirEntry, ignore::Error>>,
{
    collect_walk_entries(entries, "Failed to traverse source directory", |file| {
        file_matches_language(file, lang)
    })
}

pub(super) fn collect_batch_source_files(path: &Path, lang: SupportLang) -> Result<Vec<PathBuf>> {
    if crate::safe_write::mcp_primary_target_for(path).is_some() {
        return Ok(if file_matches_language(path, lang) {
            vec![path.to_path_buf()]
        } else {
            Vec::new()
        });
    }
    if !path.exists() {
        anyhow::bail!("Path not found: {}", path.display());
    }

    if path.is_file() {
        if file_matches_language(path, lang) {
            return Ok(vec![path.to_path_buf()]);
        }
        return Ok(Vec::new());
    }

    collect_source_files(path, lang)
}

pub(crate) fn file_matches_language(path: &Path, lang: SupportLang) -> bool {
    let Some(extension) = path.extension().and_then(|ext| ext.to_str()) else {
        return false;
    };
    ast_language_type_spec(lang)
        .map(|(_, extensions)| {
            extensions
                .iter()
                .any(|ext| extension.eq_ignore_ascii_case(ext))
        })
        .unwrap_or(false)
}

pub(super) fn build_line_starts(source: &str) -> Vec<usize> {
    let mut line_starts = vec![0];
    for (index, byte) in source.as_bytes().iter().enumerate() {
        if *byte == b'\n' {
            line_starts.push(index + 1);
        }
    }
    line_starts
}

pub(super) fn line_number_for_byte(line_starts: &[usize], byte_offset: usize) -> usize {
    line_starts.partition_point(|start| *start <= byte_offset)
}

pub(super) fn extract_metavar_env(
    source: &str,
    env: &ast_grep_core::meta_var::MetaVarEnv<'_, ast_grep_core::tree_sitter::StrDoc<SupportLang>>,
) -> HashMap<String, String> {
    let mut extracted = HashMap::new();

    for variable in env.get_matched_variables() {
        match variable {
            MetaVariable::Capture(name, _) => {
                if let Some(node) = env.get_match(&name) {
                    extracted.insert(name, node.text().to_string());
                }
            }
            MetaVariable::MultiCapture(name) => {
                let nodes = env.get_multiple_matches(&name);
                if let (Some(first), Some(last)) = (nodes.first(), nodes.last()) {
                    extracted.insert(
                        name,
                        source[first.range().start..last.range().end].to_string(),
                    );
                }
            }
            MetaVariable::Dropped(_) | MetaVariable::Multiple => {}
        }
    }

    extracted
}

pub(super) fn extract_structured_meta_variables(
    env: &ast_grep_core::meta_var::MetaVarEnv<'_, ast_grep_core::tree_sitter::StrDoc<SupportLang>>,
) -> AstMetaVariables {
    let mut extracted = AstMetaVariables::default();

    for variable in env.get_matched_variables() {
        match variable {
            MetaVariable::Capture(name, _) => {
                if let Some(node) = env.get_match(&name) {
                    extracted.single.insert(
                        name,
                        AstMetaVariableCapture {
                            text: node.text().to_string(),
                            byte_range: node.range(),
                        },
                    );
                }
            }
            MetaVariable::MultiCapture(name) => {
                let nodes = env.get_multiple_matches(&name);
                let captures: Vec<AstMetaVariableCapture> = nodes
                    .into_iter()
                    .map(|node| AstMetaVariableCapture {
                        text: node.text().to_string(),
                        byte_range: node.range(),
                    })
                    .collect();
                if !captures.is_empty() {
                    extracted.multi.insert(name, captures);
                }
            }
            MetaVariable::Dropped(_) | MetaVariable::Multiple => {}
        }
    }

    extracted
}

pub(super) fn merge_structured_meta_variables(
    target: &mut AstMetaVariables,
    other: AstMetaVariables,
) {
    target.single.extend(other.single);
    for (name, captures) in other.multi {
        target.multi.entry(name).or_default().extend(captures);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicUsize, Ordering as AtomicOrdering};
    use tempfile::tempdir;

    fn temp_entries(dir: &Path) -> Vec<String> {
        fs::read_dir(dir)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .collect()
    }

    #[test]
    fn rewrite_source_refuses_files_over_the_existing_size_limit() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("large.py");
        fs::File::create(&file)
            .unwrap()
            .set_len(MAX_REWRITE_FILE_BYTES + 1)
            .unwrap();
        let target = crate::safe_write::AnchoredTarget::open(&file).unwrap();

        let err = match load_rewrite_source(&file, &target) {
            Ok(_) => panic!("oversized rewrite source must fail closed"),
            Err(err) => err,
        };
        let msg = format!("{err:#}");
        assert!(
            msg.contains("exceeds") && msg.contains(&MAX_REWRITE_FILE_BYTES.to_string()),
            "unexpected error: {msg}"
        );

        let exact = dir.path().join("exact.py");
        fs::File::create(&exact)
            .unwrap()
            .set_len(MAX_REWRITE_FILE_BYTES)
            .unwrap();
        let exact_target = crate::safe_write::AnchoredTarget::open(&exact).unwrap();
        assert!(load_rewrite_source(&exact, &exact_target)
            .unwrap()
            .is_none());
    }

    #[test]
    fn load_search_source_skips_files_over_size_limit() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("large_search.py");
        fs::File::create(&file)
            .unwrap()
            .set_len(MAX_REWRITE_FILE_BYTES + 1)
            .unwrap();

        assert!(load_search_source(&file).unwrap().is_none());
    }

    #[test]
    fn mcp_rewrite_read_refuses_leaf_swap_after_enumeration() {
        let dir = tempdir().unwrap();
        let outside_dir = tempdir().unwrap();
        let source = dir.path().join("source.py");
        let outside = outside_dir.path().join("outside.py");
        let saved = dir.path().join("source.validated.py");
        let original = "value = 1\n";
        let sentinel = "value = 1\noutside_secret_sentinel\n";
        fs::write(&source, original).unwrap();
        fs::write(&outside, sentinel).unwrap();

        let candidates = collect_source_files(dir.path(), SupportLang::Python).unwrap();
        assert_eq!(candidates, vec![source.clone()]);
        let backend = AstBackend::new();
        let plan = backend
            .plan_rewrites(
                "value = 1",
                "value = 2",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();
        fs::rename(&source, &saved).unwrap();
        #[cfg(unix)]
        let symlinked = std::os::unix::fs::symlink(&outside, &source).is_ok();
        #[cfg(windows)]
        let symlinked = std::os::windows::fs::symlink_file(&outside, &source).is_ok();
        if symlinked {
            let read_error = load_search_source(&source).unwrap_err();
            assert!(!format!("{read_error:#}").contains("outside_secret_sentinel"));
        } else {
            // Read-only loads accept a hard link; the write paths below must still refuse it.
            fs::hard_link(&outside, &source).unwrap();
        }

        assert!(plan.generate_diff().is_err());
        assert!(AstBackend::apply_rewrites(&plan).is_err());
        assert_eq!(fs::read_to_string(outside).unwrap(), sentinel);
        assert_eq!(fs::read_to_string(saved).unwrap(), original);
    }

    #[test]
    fn atomic_write_replaces_target_and_cleans_temp_files() {
        let dir = tempdir().unwrap();
        let file_path = dir.path().join("fixture.py");
        fs::write(&file_path, "before\n").unwrap();

        atomic_write_file(&file_path, b"after\n").unwrap();

        assert_eq!(fs::read_to_string(&file_path).unwrap(), "after\n");
        assert!(
            temp_entries(dir.path())
                .into_iter()
                .all(|entry| !entry.starts_with(".tg_tmp_")),
            "temporary files should be removed after success"
        );
    }

    #[test]
    fn atomic_write_cleans_temp_files_after_failure() {
        let dir = tempdir().unwrap();
        let file_path = dir.path().join("fixture.py");
        fs::write(&file_path, "before\n").unwrap();

        let error = atomic_write_file_with_hook(&file_path, b"after\n", |_| {
            anyhow::bail!("injected rename failure")
        })
        .unwrap_err();

        assert!(
            error.to_string().contains("injected rename failure"),
            "unexpected error: {error:#}"
        );
        assert_eq!(fs::read_to_string(&file_path).unwrap(), "before\n");
        assert!(
            temp_entries(dir.path())
                .into_iter()
                .all(|entry| !entry.starts_with(".tg_tmp_")),
            "temporary files should be removed after failure"
        );
    }

    #[test]
    fn direct_write_overwrites_target_without_creating_temp_files() {
        let dir = tempdir().unwrap();
        let file_path = dir.path().join("fixture.py");
        fs::write(&file_path, "before\n").unwrap();

        direct_write_file(&file_path, b"after\n").unwrap();

        assert_eq!(fs::read_to_string(&file_path).unwrap(), "after\n");
        assert!(
            temp_entries(dir.path())
                .into_iter()
                .all(|entry| !entry.starts_with(".tg_tmp_")),
            "direct-write path should not leave temporary files behind"
        );
    }

    #[test]
    fn apply_edit_set_stops_after_injected_failure_and_leaves_remaining_files_unmodified() {
        let dir = tempdir().unwrap();
        let first_file = dir.path().join("a.py");
        let second_file = dir.path().join("b.py");
        let third_file = dir.path().join("c.py");
        fs::write(&first_file, "def a(x): return x\n").unwrap();
        fs::write(&second_file, "def b(y): return y\n").unwrap();
        fs::write(&third_file, "def c(z): return z\n").unwrap();

        let backend = AstBackend::new();
        let plan = backend
            .plan_rewrites(
                "def $F($$$ARGS): return $EXPR",
                "lambda $$$ARGS: $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        let apply_attempts = AtomicUsize::new(0);
        let error = apply_edit_set_with_writer(
            &plan.edits,
            None,
            ApplyExecution::Sequential,
            &|file, contents| {
                if apply_attempts.fetch_add(1, AtomicOrdering::SeqCst) == 1 {
                    anyhow::bail!("injected apply failure for {}", file.display());
                }
                atomic_write_file(file, contents)
            },
        )
        .unwrap_err();

        let message = format!("{error:#}");
        assert!(
            message.contains("injected apply failure"),
            "unexpected error: {message}"
        );
        assert_eq!(fs::read_to_string(&first_file).unwrap(), "lambda x: x\n");
        assert_eq!(
            fs::read_to_string(&second_file).unwrap(),
            "def b(y): return y\n"
        );
        assert_eq!(
            fs::read_to_string(&third_file).unwrap(),
            "def c(z): return z\n"
        );
        assert!(
            temp_entries(dir.path())
                .into_iter()
                .all(|entry| !entry.starts_with(".tg_tmp_")),
            "temporary files should be removed after mid-apply failure"
        );
    }

    fn write_search_fixture(
        dir: &std::path::Path,
        relative_path: &str,
        contents: impl AsRef<[u8]>,
    ) -> PathBuf {
        let path = dir.join(relative_path);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).unwrap();
        }
        fs::write(&path, contents).unwrap();
        path
    }

    fn matched_files(matches: &[AstMatch]) -> Vec<PathBuf> {
        matches.iter().map(|entry| entry.file.clone()).collect()
    }

    fn search_type_matches(path: &std::path::Path, lang: SupportLang) -> bool {
        build_ast_search_types(lang)
            .unwrap()
            .matched(path, false)
            .is_whitelist()
    }

    #[test]
    fn search_prefilter_false_negative_three_category() {
        let dir = tempdir().unwrap();
        let matching = write_search_fixture(dir.path(), "matching.py", "def keep(x): return x\n");
        write_search_fixture(
            dir.path(),
            "literal_only.py",
            "def keep(x):\n    value = return_value(x)\n    return_value = x\n",
        );
        write_search_fixture(dir.path(), "neither.py", "print('nothing to see here')\n");

        let backend = AstBackend::new();
        let matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert_eq!(matched_files(&matches), vec![matching]);
    }

    #[test]
    fn search_respects_gitignore_for_parallel_walk() {
        let dir = tempdir().unwrap();
        write_search_fixture(dir.path(), ".gitignore", "*.generated.py\n");
        let visible = write_search_fixture(dir.path(), "visible.py", "def keep(x): return x\n");
        write_search_fixture(
            dir.path(),
            "ignored.generated.py",
            "def ignored(x): return x\n",
        );

        let backend = AstBackend::new();
        let matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert_eq!(matched_files(&matches), vec![visible]);
    }

    #[test]
    fn collect_ast_search_files_applies_type_filters_and_gitignore() {
        let dir = tempdir().unwrap();
        let nested = dir.path().join("nested");
        fs::create_dir_all(&nested).unwrap();
        write_search_fixture(dir.path(), ".gitignore", "*.generated.py\n");
        let uppercase = write_search_fixture(dir.path(), "UPPER.PY", "def upper(x): return x\n");
        let pyw = write_search_fixture(dir.path(), "window.pyw", "def gui(x): return x\n");
        let nested_py = write_search_fixture(&nested, "nested.py", "def nested(x): return x\n");
        write_search_fixture(
            dir.path(),
            "ignored.generated.py",
            "def ignored(x): return x\n",
        );
        write_search_fixture(dir.path(), "notes.txt", "def text(x): return x\n");
        write_search_fixture(dir.path(), "no_extension", "def plain(x): return x\n");

        let files = collect_ast_search_files(dir.path(), SupportLang::Python).unwrap();
        let mut expected = vec![nested_py, uppercase, pyw];
        expected.sort_unstable();

        assert_eq!(files, expected);
    }

    #[test]
    fn search_type_filter_handles_python_edge_cases() {
        let dir = tempdir().unwrap();
        let uppercase = write_search_fixture(dir.path(), "UPPER.PY", "def upper(x): return x\n");
        let pyw = write_search_fixture(dir.path(), "window.pyw", "def gui(x): return x\n");
        write_search_fixture(dir.path(), "no_extension", "def plain(x): return x\n");
        write_search_fixture(dir.path(), "notes.txt", "def text(x): return x\n");

        let backend = AstBackend::new();
        let matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert_eq!(matched_files(&matches), vec![uppercase, pyw]);
        assert!(!search_type_matches(
            std::path::Path::new(""),
            SupportLang::Python
        ));
    }

    #[test]
    fn search_prefilter_matches_results_without_prefilter() {
        let dir = tempdir().unwrap();
        write_search_fixture(dir.path(), "keep.py", "def keep(x): return x\n");
        write_search_fixture(
            dir.path(),
            "literal_only.py",
            "def literal_only(x):\n    return_value = x\n    return return_value\n",
        );
        write_search_fixture(dir.path(), "skip.py", "print('no return literal here')\n");

        let backend = AstBackend::new();
        let with_prefilter = backend
            .search_with_prefilter(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
                true,
            )
            .unwrap();
        let without_prefilter = backend
            .search_with_prefilter(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
                false,
            )
            .unwrap();

        assert_eq!(with_prefilter, without_prefilter);
    }

    #[test]
    fn search_prefilter_falls_back_for_wildcard_only_patterns() {
        let pattern = compile_ast_pattern("$F($$$ARGS)", SupportLang::Python).unwrap();
        assert_eq!(extract_prefilter_literal(&pattern.pattern), None);

        let dir = tempdir().unwrap();
        write_search_fixture(dir.path(), "calls.py", "first(a)\nsecond(b, c)\n");

        let backend = AstBackend::new();
        let with_prefilter = backend
            .search_with_prefilter("$F($$$ARGS)", "python", dir.path().to_str().unwrap(), true)
            .unwrap();
        let without_prefilter = backend
            .search_with_prefilter("$F($$$ARGS)", "python", dir.path().to_str().unwrap(), false)
            .unwrap();

        assert_eq!(with_prefilter, without_prefilter);
        assert!(!with_prefilter.is_empty());
    }

    #[test]
    fn search_for_cli_matches_backend_search_projection() {
        let dir = tempdir().unwrap();
        let alpha = write_search_fixture(
            dir.path(),
            "alpha.py",
            "def keep(x): return x\ndef also_keep(y): return y\n",
        );
        let beta = write_search_fixture(dir.path(), "beta.py", "def beta(z): return z\n");

        let backend = AstBackend::new();
        let full_matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();
        let cli_matches = backend
            .search_for_cli(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        let projected_full: Vec<(PathBuf, usize, String)> = full_matches
            .into_iter()
            .map(|matched| (matched.file, matched.line, matched.matched_text))
            .collect();
        let projected_cli: Vec<(PathBuf, usize, String)> = cli_matches
            .into_iter()
            .flat_map(|file_matches| {
                let file = file_matches.file;
                file_matches
                    .matches
                    .into_iter()
                    .map(move |matched| (file.clone(), matched.line, matched.matched_text))
            })
            .collect();

        assert_eq!(projected_cli, projected_full);
        assert_eq!(projected_cli[0].0, alpha);
        assert_eq!(projected_cli[2].0, beta);
    }

    #[test]
    fn search_skips_binary_files_without_error() {
        let dir = tempdir().unwrap();
        write_search_fixture(
            dir.path(),
            "binary.py",
            b"def hidden(x): return x\0garbage\n",
        );
        let text = write_search_fixture(dir.path(), "text.py", "def shown(x): return x\n");

        let backend = AstBackend::new();
        let matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert_eq!(matched_files(&matches), vec![text]);
    }

    #[test]
    fn search_handles_empty_dir_and_no_matching_files() {
        let empty_dir = tempdir().unwrap();
        let no_match_dir = tempdir().unwrap();
        write_search_fixture(no_match_dir.path(), "notes.txt", "def text(x): return x\n");

        let backend = AstBackend::new();
        let empty_matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                empty_dir.path().to_str().unwrap(),
            )
            .unwrap();
        let no_match_results = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                no_match_dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert!(empty_matches.is_empty());
        assert!(no_match_results.is_empty());
    }

    #[test]
    fn search_handles_utf8_bom_prefixed_python_files() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("bom.py");
        let mut bytes = UTF8_BOM.to_vec();
        bytes.extend_from_slice(b"def bom(x): return x\n");
        fs::write(&path, bytes).unwrap();

        let backend = AstBackend::new();
        let matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].file, path);
        assert_eq!(matches[0].line, 1);
        assert_eq!(matches[0].candidate.byte_range.start, UTF8_BOM.len());
    }

    #[test]
    fn search_handles_large_python_files() {
        let dir = tempdir().unwrap();
        let large_file = dir.path().join("large.py");
        let mut source = String::from("def target(x): return x\n");
        while source.len() <= 11 * 1024 * 1024 {
            source.push_str("print('filler line to keep the parser busy')\n");
        }
        fs::write(&large_file, source).unwrap();

        let backend = AstBackend::new();
        let matches = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].file, large_file);
    }

    #[test]
    fn search_results_are_sorted_deterministically() {
        let dir = tempdir().unwrap();
        let a_path = write_search_fixture(
            dir.path(),
            "a.py",
            "def first(x): return x\ndef second(y): return y\n",
        );
        let z_path = write_search_fixture(dir.path(), "z.py", "def last(z): return z\n");

        let backend = AstBackend::new();
        let first = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();
        let second = backend
            .search(
                "def $F($$$ARGS): return $EXPR",
                "python",
                dir.path().to_str().unwrap(),
            )
            .unwrap();

        assert_eq!(first, second);
        assert_eq!(first.len(), 3);
        assert_eq!(first[0].file, a_path);
        assert_eq!(first[0].line, 1);
        assert_eq!(first[1].file, a_path);
        assert_eq!(first[1].line, 2);
        assert_eq!(first[2].file, z_path);
        assert_eq!(first[2].line, 1);
    }

    #[test]
    fn verify_uses_byte_offsets_after_atomic_apply() {
        let dir = tempdir().unwrap();
        let file_path = dir.path().join("fixture.py");
        fs::write(
            &file_path,
            "def f(x): return x\ndef g(a, b, c): return a + b + c\n",
        )
        .unwrap();

        let backend = AstBackend::new();
        let plan = backend
            .plan_and_apply(
                "def $F($$$ARGS): return $EXPR",
                "lambda $$$ARGS: $EXPR",
                "python",
                file_path.to_str().unwrap(),
            )
            .unwrap();

        let verification = plan.verify(&backend).unwrap();
        assert_eq!(verification.total_edits, 2);
        assert_eq!(verification.verified, 2);
        assert!(verification.mismatches.is_empty());
    }

    #[test]
    fn test_c3_f9_collect_ast_search_files_propagates_walker_error() {
        let dir = tempdir().unwrap();
        let a_py = write_search_fixture(dir.path(), "a.py", "def a(): return 1\n");
        let b_py = write_search_fixture(dir.path(), "b.py", "def b(): return 2\n");
        let mut expected = vec![a_py, b_py];
        expected.sort_unstable();

        let walker_err = || {
            ignore::Error::Io(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "injected walker error",
            ))
        };

        let search_entries = build_ast_search_walk_builder(dir.path(), SupportLang::Python)
            .unwrap()
            .build()
            .chain(std::iter::once(Err(walker_err())));
        assert!(collect_ast_search_files_from_iter(search_entries).is_err());

        let source_entries = WalkBuilder::new(dir.path())
            .hidden(true)
            .git_ignore(true)
            .build()
            .chain(std::iter::once(Err(walker_err())));
        assert!(collect_source_files_from_iter(source_entries, SupportLang::Python).is_err());

        let ok_search = build_ast_search_walk_builder(dir.path(), SupportLang::Python)
            .unwrap()
            .build();
        assert_eq!(
            collect_ast_search_files_from_iter(ok_search).unwrap(),
            expected
        );

        let ok_source = WalkBuilder::new(dir.path())
            .hidden(true)
            .git_ignore(true)
            .build();
        assert_eq!(
            collect_source_files_from_iter(ok_source, SupportLang::Python).unwrap(),
            expected
        );
    }

    fn assert_hooked_apply_aborts_without_partial_writes(
        install: fn(Box<dyn FnOnce()>),
        mutate: fn(&Path),
        expected_err: &str,
    ) {
        let single_dir = tempdir().unwrap();
        let early: Vec<PathBuf> = (0..8)
            .map(|i| {
                let p = single_dir.path().join(format!("a{i}.py"));
                fs::write(&p, "foo()\n").unwrap();
                p
            })
            .collect();
        let last_py = single_dir.path().join("z_last.py");
        fs::write(&last_py, "foo()\n").unwrap();
        let last_clone = last_py.clone();
        install(Box::new(move || mutate(&last_clone)));
        let backend = AstBackend::new();
        let err = backend
            .plan_and_apply(
                "foo()",
                "bar()",
                "python",
                single_dir.path().to_str().unwrap(),
            )
            .expect_err("single apply must fail closed");
        assert!(format!("{err:#}").contains(expected_err), "err={err:#}");
        for p in &early {
            assert_eq!(fs::read_to_string(p).unwrap(), "foo()\n");
        }

        let batch_dir = tempdir().unwrap();
        let first_js = batch_dir.path().join("a.js");
        let second_py = batch_dir.path().join("b.py");
        fs::write(&first_js, "foo();\n").unwrap();
        fs::write(&second_py, "foo()\n").unwrap();
        let second_clone = second_py.clone();
        install(Box::new(move || mutate(&second_clone)));
        let rules = vec![
            BatchRewriteRule {
                pattern: "foo()".to_string(),
                replacement: "bar()".to_string(),
                lang: "javascript".to_string(),
            },
            BatchRewriteRule {
                pattern: "foo()".to_string(),
                replacement: "baz()".to_string(),
                lang: "python".to_string(),
            },
        ];
        let batch_err = backend
            .plan_and_apply_batch(&rules, batch_dir.path().to_str().unwrap())
            .expect_err("batch apply must fail closed");
        assert!(
            format!("{batch_err:#}").contains(expected_err),
            "err={batch_err:#}"
        );
        assert_eq!(fs::read_to_string(&first_js).unwrap(), "foo();\n");
    }

    #[test]
    fn plan_and_apply_post_preflight_size_growth_leaves_earlier_files_untouched() {
        assert_hooked_apply_aborts_without_partial_writes(
            set_after_rewrite_preflight_hook,
            |p| {
                fs::OpenOptions::new()
                    .write(true)
                    .open(p)
                    .unwrap()
                    .set_len(MAX_REWRITE_FILE_BYTES + 1)
                    .unwrap()
            },
            "exceeds",
        );
    }

    #[test]
    fn plan_and_apply_post_planning_staleness_leaves_earlier_files_untouched() {
        assert_hooked_apply_aborts_without_partial_writes(
            set_before_rewrite_apply_hook,
            |p| fs::write(p, "stale_change()\n").unwrap(),
            "stale",
        );
    }
}
