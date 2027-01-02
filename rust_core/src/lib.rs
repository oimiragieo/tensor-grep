#![allow(clippy::useless_conversion)]

pub mod apply_report;

/// Strip Windows extended-length drive/UNC prefixes while preserving device namespaces.
pub fn clean_windows_extended_path(path: &std::path::Path) -> String {
    let text = path.to_string_lossy();
    if text
        .get(..8)
        .is_some_and(|prefix| prefix.eq_ignore_ascii_case(r"\\?\UNC\"))
    {
        return format!(r"\\{}", &text[8..]);
    }
    if let Some(rest) = text.strip_prefix(r"\\?\") {
        let mut chars = rest.chars();
        if let (Some(drive), Some(':'), Some(sep)) = (chars.next(), chars.next(), chars.next()) {
            if drive.is_ascii_alphabetic() && (sep == '\\' || sep == '/') {
                return rest.to_string();
            }
        }
    }
    text.into_owned()
}

/// Write a path losslessly on Unix (`OsStrExt::as_bytes`) and lossy UTF-8 elsewhere.
pub fn write_path_bytes(out: &mut Vec<u8>, path: &std::path::Path) {
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        out.extend_from_slice(path.as_os_str().as_bytes());
    }
    #[cfg(not(unix))]
    {
        out.extend_from_slice(path.to_string_lossy().as_bytes());
    }
}
pub mod backend_ast;
pub mod backend_ast_workflow;
pub mod backend_cpu;
pub mod broken_pipe;
pub mod cli;
pub mod cross_encoder;
#[cfg(all(test, windows))]
mod cross_encoder_loader_tests;
mod cross_encoder_pins;
mod cross_encoder_runtime;
pub mod crossover;
pub mod editor_plane;
#[cfg(feature = "native-embeddings")]
pub mod embeddings;
pub mod exit_codes;
pub mod flag_overrides;
pub mod frontdoor_hops;
pub mod gpu_bitparallel;
#[cfg(feature = "cuda")]
pub mod gpu_native;
pub mod hyperflex_dfa;
pub mod index;
pub mod index_cache;
pub mod index_lock;
pub mod index_mmap;
pub mod managed_runtime_acl_policy;
#[cfg(windows)]
pub mod managed_runtime_acl_reader;
#[cfg(all(test, windows))]
mod managed_runtime_acl_test_fixture;
#[cfg(windows)]
pub mod managed_runtime_dispatch;
#[cfg(windows)]
pub mod managed_runtime_entry;
#[cfg(windows)]
pub(crate) mod managed_runtime_handoff;
pub mod managed_runtime_python;
#[cfg(windows)]
pub mod managed_runtime_resolver;
pub mod managed_runtime_selection;
#[cfg(windows)]
pub use managed_runtime_dispatch::prepare_main_startup;
pub mod interrupt;
pub mod machine_key;
#[cfg(windows)]
pub mod managed_runtime_windows_file;
#[cfg(windows)]
mod managed_runtime_windows_sid;
#[cfg(windows)]
pub mod managed_runtime_windows_token;
pub mod mmap_arrow;
pub mod native_search;
pub mod python_sidecar;
pub mod regex_hint;
pub mod rg_passthrough;
pub mod root_ignore;
pub mod routing;
pub mod runtime_paths;
pub mod safe_write;
pub mod search_error;
mod search_file_open;
pub mod structural_index;
pub mod trusted_program;
mod typed_stdin;
#[cfg(unix)]
mod unix_signal_forward;
pub mod win_job;

use crate::backend_ast::{collect_source_files, resolve_language, AstBackend};
use crate::backend_cpu::CpuBackend;
use arrow_array::Array;
use arrow_array::StringArray;
use mmap_arrow::create_arrow_string_array_from_mmap;
use pyo3::prelude::*;
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::sync::Arc;

fn python_search_path(path: PathBuf) -> OsString {
    #[cfg(windows)]
    {
        clean_windows_extended_path(&path).into()
    }
    #[cfg(not(windows))]
    {
        path.into_os_string()
    }
}

#[pyfunction]
fn _open_search_file_handle(path: &str) -> PyResult<usize> {
    let file = crate::search_file_open::open_search_file_nofollow(Path::new(path))
        .map_err(|error| pyo3::exceptions::PyRuntimeError::new_err(error.to_string()))?;
    #[cfg(unix)]
    {
        use std::os::fd::IntoRawFd;
        Ok(file.into_raw_fd() as usize)
    }
    #[cfg(windows)]
    {
        use std::os::windows::io::IntoRawHandle;
        Ok(file.into_raw_handle() as usize)
    }
    #[cfg(not(any(unix, windows)))]
    {
        drop(file);
        Err(pyo3::exceptions::PyRuntimeError::new_err(
            "no-follow search open is unsupported on this platform",
        ))
    }
}

/// Reads a file into a zero-copy Arrow StringArray and exports it as a PyCapsule
#[pyfunction]
fn read_mmap_to_arrow(py: Python<'_>, filepath: &str) -> PyResult<Py<PyAny>> {
    // 1. Release the GIL while we map the file and scan for newlines
    let string_array = py.detach(|| {
        create_arrow_string_array_from_mmap(filepath)
            .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("mmap failed: {}", e)))
    })?;

    // 2. Wrap the zero-copy StringArray into a PyO3-Arrow PyArray
    let py_array = pyo3_arrow::PyArray::from_array_ref(Arc::new(string_array));

    // 3. Export to a Python Arrow object (returns a PyCapsule wrapping the C Data Interface)
    let exported = py_array.to_pyarrow(py)?;
    Ok(exported.unbind())
}

/// Reads a file into a zero-copy Arrow StringArray and yields it in chunks (slices)
/// to prevent GPU Out-Of-Memory errors when the file exceeds available VRAM.
#[pyfunction]
#[pyo3(signature = (filepath, max_bytes))]
fn read_mmap_to_arrow_chunked(
    py: Python<'_>,
    filepath: &str,
    max_bytes: usize,
) -> PyResult<Vec<Py<PyAny>>> {
    // 1. Map the entire file and build offsets (zero-copy)
    let string_array = py.detach(|| {
        create_arrow_string_array_from_mmap(filepath)
            .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("mmap failed: {}", e)))
    })?;

    let mut py_chunks = Vec::new();
    let total_len = string_array.len();
    let mut current_idx = 0;

    // 2. Slice the Arrow array based on the byte capacity
    // Slicing an Arrow array is zero-copy (it just adjusts the offset/length metadata)
    while current_idx < total_len {
        let mut slice_len = 0;
        let mut current_bytes = 0;

        // Find how many strings fit into `max_bytes`
        while current_idx + slice_len < total_len {
            // Note: In a highly optimized version, we could binary search the offsets
            // array directly instead of iterating string by string.
            let str_len = string_array.value_length(current_idx + slice_len) as usize;
            if current_bytes + str_len > max_bytes && slice_len > 0 {
                break; // Limit reached
            }
            current_bytes += str_len;
            slice_len += 1;
        }

        // Create a zero-copy slice of the StringArray
        let sliced_array =
            StringArray::from(string_array.slice(current_idx, slice_len).into_data());

        let py_array = pyo3_arrow::PyArray::from_array_ref(Arc::new(sliced_array));

        let exported = py_array.to_pyarrow(py)?;
        py_chunks.push(exported.unbind());

        current_idx += slice_len;
    }

    Ok(py_chunks)
}

fn rewrite_error(err: impl std::fmt::Display) -> PyErr {
    pyo3::exceptions::PyRuntimeError::new_err(format!("AST rewrite failed: {err}"))
}

/// The files an AST rewrite plan reads under each path, so a search can read the same ones.
#[pyfunction]
fn ast_source_files(paths: Vec<PathBuf>, lang: &str) -> PyResult<Vec<OsString>> {
    let language = resolve_language(lang).map_err(rewrite_error)?;
    let mut files = Vec::new();
    for path in paths {
        let found = collect_source_files(&path, language).map_err(rewrite_error)?;
        files.extend(found.into_iter().map(python_search_path));
    }
    Ok(files)
}

/// Return native AST rewrite plan JSON through the PyO3 wheel extension.
#[pyfunction]
fn ast_rewrite_plan_json(
    pattern: &str,
    replacement: &str,
    lang: &str,
    path: &str,
) -> PyResult<String> {
    let backend = AstBackend::new();
    let plan = backend
        .plan_rewrites(pattern, replacement, lang, path)
        .map_err(rewrite_error)?;
    serde_json::to_string_pretty(&plan).map_err(rewrite_error)
}

/// Apply native AST rewrites through the PyO3 wheel extension.
#[pyfunction]
fn ast_rewrite_apply_json(
    pattern: &str,
    replacement: &str,
    lang: &str,
    path: &str,
) -> PyResult<String> {
    let backend = AstBackend::new();
    let plan = backend
        .plan_and_apply(pattern, replacement, lang, path)
        .map_err(rewrite_error)?;
    let payload = serde_json::json!({
        "version": plan.version,
        "routing_backend": plan.routing_backend,
        "routing_reason": plan.routing_reason,
        "sidecar_used": plan.sidecar_used,
        "checkpoint": null,
        "audit_manifest": null,
        "plan": &plan,
        "verification": null,
        "validation": null,
    });
    serde_json::to_string_pretty(&payload).map_err(rewrite_error)
}

/// Python bindings for the Rust CPU backend
#[pyclass]
pub struct RustBackend {
    inner: CpuBackend,
}

fn rust_backend_py_err(prefix: &str, err: anyhow::Error) -> PyErr {
    if crate::native_search::is_native_search_open_failure(&err) {
        pyo3::exceptions::PyRuntimeError::new_err(format!(
            "{prefix}: [NativeSearchOpenFailure] {err}"
        ))
    } else {
        pyo3::exceptions::PyRuntimeError::new_err(format!("{prefix}: {err}"))
    }
}

#[pymethods]
impl RustBackend {
    #[new]
    fn new() -> Self {
        RustBackend {
            inner: CpuBackend::new(),
        }
    }

    /// Search a file or directory using the Rust memmap2 backend
    #[allow(clippy::useless_conversion)]
    fn search(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
        invert_match: bool,
    ) -> PyResult<Vec<(usize, String)>> {
        self.inner
            .search(pattern, path, ignore_case, fixed_strings, invert_match)
            .map_err(|e| rust_backend_py_err("Rust search failed", e))
    }

    /// Search a file or directory without following explicit leaf symlinks
    #[allow(clippy::useless_conversion)]
    fn search_nofollow(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
        invert_match: bool,
    ) -> PyResult<Vec<(usize, String)>> {
        self.inner
            .search_nofollow(pattern, path, ignore_case, fixed_strings, invert_match)
            .map_err(|e| rust_backend_py_err("Rust search failed", e))
    }

    /// Fast-path count implementation that only returns the number of matches
    #[allow(clippy::useless_conversion)]
    fn count_matches(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
    ) -> PyResult<usize> {
        self.inner
            .count_matches(pattern, path, ignore_case, fixed_strings, false)
            .map_err(|e| rust_backend_py_err("Rust count failed", e))
    }

    /// Fast-path count implementation without following explicit leaf symlinks
    #[allow(clippy::useless_conversion)]
    fn count_matches_nofollow(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
    ) -> PyResult<usize> {
        self.inner
            .count_matches_nofollow(pattern, path, ignore_case, fixed_strings, false)
            .map_err(|e| rust_backend_py_err("Rust count failed", e))
    }

    /// Search a file or directory and return `(file, line_number, text)` tuples
    #[allow(clippy::useless_conversion)]
    fn search_with_paths(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
        invert_match: bool,
    ) -> PyResult<Vec<(OsString, usize, String)>> {
        self.inner
            .search_with_paths(pattern, path, ignore_case, fixed_strings, invert_match)
            .map(|matches| {
                matches
                    .into_iter()
                    .map(|m| (python_search_path(m.file), m.line, m.text))
                    .collect()
            })
            .map_err(|e| rust_backend_py_err("Rust search failed", e))
    }

    /// Search a file or directory without following explicit leaf symlinks, returning `(file, line_number, text)`
    #[allow(clippy::useless_conversion)]
    fn search_with_paths_nofollow(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
        invert_match: bool,
    ) -> PyResult<Vec<(OsString, usize, String)>> {
        self.inner
            .search_with_paths_nofollow(pattern, path, ignore_case, fixed_strings, invert_match)
            .map(|matches| {
                matches
                    .into_iter()
                    .map(|m| (python_search_path(m.file), m.line, m.text))
                    .collect()
            })
            .map_err(|e| rust_backend_py_err("Rust search failed", e))
    }

    /// Count matching lines per file and return `(file, count)` tuples
    #[allow(clippy::useless_conversion)]
    fn count_matches_with_paths(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
    ) -> PyResult<Vec<(OsString, usize)>> {
        self.inner
            .count_matches_with_paths(pattern, path, ignore_case, fixed_strings, false)
            .map(|counts| {
                counts
                    .into_iter()
                    .map(|(file, count)| (python_search_path(file), count))
                    .collect()
            })
            .map_err(|e| rust_backend_py_err("Rust count failed", e))
    }

    /// Count matching lines per file without following explicit leaf symlinks, returning `(file, count)`
    #[allow(clippy::useless_conversion)]
    fn count_matches_with_paths_nofollow(
        &self,
        pattern: &str,
        path: &str,
        ignore_case: bool,
        fixed_strings: bool,
    ) -> PyResult<Vec<(OsString, usize)>> {
        self.inner
            .count_matches_with_paths_nofollow(pattern, path, ignore_case, fixed_strings, false)
            .map(|counts| {
                counts
                    .into_iter()
                    .map(|(file, count)| (python_search_path(file), count))
                    .collect()
            })
            .map_err(|e| rust_backend_py_err("Rust count failed", e))
    }

    /// Passthrough to the system ripgrep binary with full flag support
    #[allow(clippy::too_many_arguments)]
    fn execute_ripgrep(
        &self,
        patterns: Vec<String>,
        path: String,
        ignore_case: bool,
        fixed_strings: bool,
        invert_match: bool,
        count: bool,
        count_matches: bool,
        line_number: bool,
        column: bool,
        only_matching: bool,
        context: Option<usize>,
        before_context: Option<usize>,
        after_context: Option<usize>,
        max_count: Option<usize>,
        word_regexp: bool,
        smart_case: bool,
        globs: Vec<String>,
        no_ignore: bool,
        no_ignore_dot: bool,
        no_ignore_exclude: bool,
        no_ignore_files: bool,
        no_ignore_global: bool,
        no_ignore_parent: bool,
        no_ignore_vcs: bool,
        hidden: bool,
        follow: bool,
        text: bool,
        files_with_matches: bool,
        files_without_match: bool,
        file_types: Vec<String>,
        color: Option<String>,
        replace: Option<String>,
        passthru: bool,
        no_config: bool,
        pcre2: bool,
        max_filesize: Option<String>,
        no_line_number: bool,
        path_separator: Option<String>,
        vimgrep: bool,
        sort_files: bool,
        max_depth: Option<usize>,
        null: bool,
        null_data: bool,
    ) -> PyResult<i32> {
        use crate::rg_passthrough::{execute_ripgrep_search, RipgrepSearchArgs};
        let args = RipgrepSearchArgs {
            files: false,
            json: false,
            ignore_case,
            fixed_strings,
            no_fixed_strings: false,
            invert_match,
            no_invert_match: false,
            count,
            count_matches,
            line_number,
            no_line_number,
            column,
            only_matching,
            context,
            before_context,
            after_context,
            max_count,
            word_regexp,
            smart_case,
            globs,
            ignore: false,
            no_ignore,
            no_ignore_dot,
            no_ignore_exclude,
            no_ignore_files,
            no_ignore_global,
            no_ignore_parent,
            no_ignore_vcs,
            require_git: false,
            hidden,
            no_hidden: false,
            follow,
            text,
            files_with_matches,
            files_without_match,
            file_types,
            color,
            path_separator,
            replace,
            vimgrep,
            passthru,
            no_config,
            sort: None,
            sort_reverse: None,
            sort_files,
            max_depth,
            null,
            null_data,
            multiline: false,
            no_multiline: false,
            multiline_dotall: false,
            no_multiline_dotall: false,
            patterns,
            paths: vec![path],
            // KNOWN_GAP (audit #100): this PyO3 FFI method is only reachable from the Python
            // CLI's own RustBackend caller, which already resolves an explicit `path` string
            // before crossing the FFI boundary -- `path` here is a required (non-Optional)
            // parameter, never inferred from an implicit/defaulted root the way the native
            // frontdoor's argv parsing can be. `false` is the safe, conservative value: it never
            // suppresses a legitimate result, and Python callers are independently protected by
            // `bootstrap.py::_requires_full_cli`, which routes any `--glob`/`-t`/`-T`/`--iglob`
            // combination to the full CLI (with its own implicit-path handling) rather than this
            // fast FFI path. If a future Python caller starts forwarding "no path given" through
            // this method, this must be wired to the real value instead of hardcoded `false`.
            path_was_implicit: false,
            pcre2,
            no_pcre2: false,
            pcre2_unicode: false,
            no_pcre2_unicode: false,
            no_crlf: false,
            no_encoding: false,
            no_mmap: false,
            no_pre: false,
            no_search_zip: false,
            auto_hybrid_regex: false,
            no_auto_hybrid_regex: false,
            unicode: false,
            no_text: false,
            no_binary: false,
            no_follow: false,
            no_glob_case_insensitive: false,
            no_ignore_file_case_insensitive: false,
            ignore_dot: false,
            ignore_exclude: false,
            ignore_files: false,
            ignore_global: false,
            ignore_messages: false,
            ignore_parent: false,
            ignore_vcs: false,
            no_one_file_system: false,
            no_block_buffered: false,
            no_byte_offset: false,
            no_column: false,
            no_context_separator: false,
            no_include_zero: false,
            no_line_buffered: false,
            no_max_columns_preview: false,
            no_trim: false,
            no_json: false,
            messages: false,
            no_stats: false,
            max_filesize,
        };
        if crate::root_ignore::needs_per_root_gitignore_scoping_for_rg(&args) {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "per-root .gitignore outside a git repository cannot be combined with ripgrep passthrough in a single invocation",
            ));
        }
        execute_ripgrep_search(&args).map_err(|e| {
            pyo3::exceptions::PyRuntimeError::new_err(format!("Ripgrep passthrough failed: {}", e))
        })
    }
}

/// A Python module implemented in Rust.
// gil_used pinned `true` (conservative). The free-threaded build (gil_used = false, #266) broke
// Linux `agent-readiness` in CI — that PR's run was cancelled by a force-push, so it merged
// unverified. Re-enable free-threading only behind a full green CI run (Linux extension load).
#[pymodule(gil_used = true)]
fn rust_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RustBackend>()?;
    m.add_function(wrap_pyfunction!(_open_search_file_handle, m)?)?;
    m.add_function(wrap_pyfunction!(read_mmap_to_arrow, m)?)?;
    m.add_function(wrap_pyfunction!(read_mmap_to_arrow_chunked, m)?)?;
    m.add_function(wrap_pyfunction!(ast_source_files, m)?)?;
    m.add_function(wrap_pyfunction!(ast_rewrite_plan_json, m)?)?;
    m.add_function(wrap_pyfunction!(ast_rewrite_apply_json, m)?)?;
    m.add_function(wrap_pyfunction!(_literal_pattern_hint, m)?)?;
    m.add_function(wrap_pyfunction!(cross_encoder_scores, m)?)?;
    m.add_function(wrap_pyfunction!(native_embeddings_ready, m)?)?;
    m.add_function(wrap_pyfunction!(native_embed_texts, m)?)?;
    m.add_function(wrap_pyfunction!(native_embed_cosine_similarity, m)?)?;
    Ok(())
}

const MAX_NATIVE_EMBED_DIM: usize = 4096;
const MAX_NATIVE_EMBED_TEXTS: usize = 4096;
const MAX_NATIVE_EMBED_TEXT_BYTES: usize = 65_536;
const MAX_NATIVE_EMBED_TOTAL_BYTES: usize = 16 * 1024 * 1024;
const MAX_NATIVE_EMBED_OUTPUT_FLOATS: usize = 4_194_304;

#[pyfunction]
fn native_embeddings_ready() -> bool {
    cfg!(feature = "native-embeddings")
}

#[pyfunction]
#[pyo3(signature = (texts, dim=256))]
fn native_embed_texts(texts: &Bound<'_, PyAny>, dim: usize) -> PyResult<Vec<Vec<f32>>> {
    if dim == 0 || dim > MAX_NATIVE_EMBED_DIM {
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "embedding dimension must be in 1..={MAX_NATIVE_EMBED_DIM}, got {dim}"
        )));
    }
    let max_texts_for_dim = MAX_NATIVE_EMBED_TEXTS.min(MAX_NATIVE_EMBED_OUTPUT_FLOATS / dim);
    let iter = texts.try_iter()?;
    let mut validated: Vec<pyo3::pybacked::PyBackedStr> = Vec::new();
    let mut total_bytes: usize = 0;
    for (idx, item) in iter.enumerate() {
        if idx >= MAX_NATIVE_EMBED_TEXTS {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "texts count {} exceeds maximum {MAX_NATIVE_EMBED_TEXTS}",
                idx + 1
            )));
        }
        if idx >= max_texts_for_dim {
            let total_floats = (idx + 1).saturating_mul(dim);
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "embedding output element count {total_floats} exceeds maximum {MAX_NATIVE_EMBED_OUTPUT_FLOATS}"
            )));
        }
        let item = item?;
        let text: pyo3::pybacked::PyBackedStr = item.extract()?;
        if text.len() > MAX_NATIVE_EMBED_TEXT_BYTES {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "texts[{idx}] byte length {} exceeds maximum {MAX_NATIVE_EMBED_TEXT_BYTES}",
                text.len()
            )));
        }
        total_bytes = total_bytes.checked_add(text.len()).ok_or_else(|| {
            pyo3::exceptions::PyValueError::new_err("aggregate text byte length overflow")
        })?;
        if total_bytes > MAX_NATIVE_EMBED_TOTAL_BYTES {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "aggregate text byte length {total_bytes} exceeds maximum {MAX_NATIVE_EMBED_TOTAL_BYTES}"
            )));
        }
        validated.push(text);
    }
    if validated.is_empty() {
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "texts count 0 must be within 1..={MAX_NATIVE_EMBED_TEXTS}"
        )));
    }
    #[cfg(feature = "native-embeddings")]
    {
        let embedder = embeddings::StaticTokenEmbeddings::deterministic_default(dim);
        Ok(validated
            .iter()
            .map(|text| embedder.embed_text(text.as_ref()))
            .collect())
    }
    #[cfg(not(feature = "native-embeddings"))]
    {
        let _ = validated;
        Err(pyo3::exceptions::PyRuntimeError::new_err(
            "native-embeddings feature is not compiled in rust_core",
        ))
    }
}

#[pyfunction]
fn native_embed_cosine_similarity(a: Vec<f32>, b: Vec<f32>) -> PyResult<f32> {
    #[cfg(feature = "native-embeddings")]
    {
        if a.len() != b.len() {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "cosine dimension mismatch: {} vs {}",
                a.len(),
                b.len()
            )));
        }
        if a.is_empty() || a.len() > MAX_NATIVE_EMBED_DIM {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "cosine vector length must be in 1..={MAX_NATIVE_EMBED_DIM}, got {}",
                a.len()
            )));
        }
        if a.iter().any(|x| !x.is_finite()) || b.iter().any(|y| !y.is_finite()) {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "cosine similarity vectors must contain only finite values",
            ));
        }
        embeddings::cosine_similarity(&a, &b).map_err(pyo3::exceptions::PyValueError::new_err)
    }
    #[cfg(not(feature = "native-embeddings"))]
    {
        let _ = (a, b);
        Err(pyo3::exceptions::PyRuntimeError::new_err(
            "native-embeddings feature is not compiled in rust_core",
        ))
    }
}

#[pyfunction]
#[pyo3(signature = (model, tokenizer, runtime, query, documents, budget_seconds=10.0))]
fn cross_encoder_scores(
    py: Python<'_>,
    model: String,
    tokenizer: String,
    runtime: String,
    query: String,
    documents: Vec<String>,
    budget_seconds: f64,
) -> PyResult<Vec<f32>> {
    py.detach(|| {
        cross_encoder::scores(
            &model,
            &tokenizer,
            &runtime,
            &query,
            &documents,
            budget_seconds,
        )
    })
    .map_err(|err| pyo3::exceptions::PyRuntimeError::new_err(err.to_string()))
}

#[pyfunction]
fn _literal_pattern_hint(pattern: &str) -> Option<&'static str> {
    regex_hint::literal_pattern_hint(pattern)
}

#[cfg(test)]
mod tests {
    use super::clean_windows_extended_path;
    use std::path::Path;

    #[test]
    fn clean_windows_extended_path_handles_mixed_case_unc_and_device_namespaces() {
        assert_eq!(
            clean_windows_extended_path(Path::new(r"\\?\UNC\server\share\tg.exe")),
            r"\\server\share\tg.exe"
        );
        assert_eq!(
            clean_windows_extended_path(Path::new(r"\\?\unc\server\share\tg.exe")),
            r"\\server\share\tg.exe"
        );
        assert_eq!(
            clean_windows_extended_path(Path::new(r"\\?\Unc\server\share\tg.exe")),
            r"\\server\share\tg.exe"
        );
        assert_eq!(
            clean_windows_extended_path(Path::new(r"\\?\C:\Users\demo\tg.exe")),
            r"C:\Users\demo\tg.exe"
        );
        assert_eq!(
            clean_windows_extended_path(Path::new(r"\\?\GLOBALROOT\Device\Harddisk0")),
            r"\\?\GLOBALROOT\Device\Harddisk0"
        );
    }

    // APFS refuses non-UTF-8 file names, so the case cannot exist on macOS.
    #[cfg(all(unix, not(target_os = "macos")))]
    #[test]
    fn python_directory_paths_preserve_non_utf8_file_identity() {
        use super::RustBackend;
        use pyo3::types::{PyAnyMethods, PyString};
        use pyo3::IntoPyObject;
        use std::collections::HashSet;
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let dir = tempfile::tempdir().unwrap();
        let files: HashSet<_> = [b"name-\xff.txt".as_slice(), b"name-\xfe.txt".as_slice()]
            .into_iter()
            .map(|name| {
                let path = dir.path().join(OsStr::from_bytes(name));
                std::fs::write(&path, b"needle\nneedle\n").unwrap();
                path.into_os_string()
            })
            .collect();
        let backend = RustBackend::new();
        let directory = dir.path().to_str().unwrap();

        for results in [
            backend.search_with_paths("needle", directory, false, true, false),
            backend.search_with_paths_nofollow("needle", directory, false, true, false),
        ] {
            let paths: HashSet<_> = results.unwrap().into_iter().map(|m| m.0).collect();
            assert_eq!(paths, files);
            pyo3::Python::initialize();
            pyo3::Python::attach(|py| {
                for path in paths {
                    let value = path.clone().into_pyobject(py).unwrap();
                    assert!(value.is_instance_of::<PyString>());
                    assert_eq!(value.extract::<std::ffi::OsString>().unwrap(), path);
                }
            });
        }
        for results in [
            backend.count_matches_with_paths("needle", directory, false, true),
            backend.count_matches_with_paths_nofollow("needle", directory, false, true),
        ] {
            let counts: std::collections::HashMap<_, _> = results.unwrap().into_iter().collect();
            assert_eq!(counts.len(), 2);
            assert!(files.iter().all(|path| counts.get(path) == Some(&2)));
        }
    }
}
