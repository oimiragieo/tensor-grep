//! What an AST search reports beside its matches.

use std::path::{Path, PathBuf};

pub fn format_oversized_ast_warning(oversized_files: usize) -> String {
    format!("tg: skipped {oversized_files} AST source file(s) exceeding 100 MiB size limit")
}

/// Names at most five of the files, with control characters escaped.
pub fn format_utf16_ast_warning(paths: &[PathBuf]) -> String {
    let named: Vec<String> = paths
        .iter()
        .take(5)
        .map(|path| {
            let escape = |c: char| match c.is_control() {
                true => c.escape_default().to_string(),
                false => c.to_string(),
            };
            let shown = crate::clean_windows_extended_path(path);
            shown.chars().map(escape).collect()
        })
        .collect();
    format!(
        "tg: {} UTF-16 source file(s) were not searched (e.g. {}); re-encode them as UTF-8 or exclude them from PATH",
        paths.len(),
        named.join(", ")
    )
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AstSearchStats<T> {
    pub matches: Vec<T>,
    pub oversized_files: usize,
    pub oversized_paths: Vec<PathBuf>,
    pub utf16_paths: Vec<PathBuf>,
}

// Not derived: that would require `T: Default`.
impl<T> Default for AstSearchStats<T> {
    fn default() -> Self {
        Self {
            matches: Vec::new(),
            oversized_files: 0,
            oversized_paths: Vec::new(),
            utf16_paths: Vec::new(),
        }
    }
}

/// Why a source file was left out of an answer that is incomplete without it.
#[derive(Clone, Copy)]
pub(super) enum AstSkip {
    Oversized,
    Utf16,
}

impl<T> AstSearchStats<T> {
    pub(super) fn record_skip(&mut self, file: &Path, skip: Option<AstSkip>) {
        match skip {
            Some(AstSkip::Oversized) => {
                self.oversized_paths.push(file.to_path_buf());
                self.oversized_files += 1;
            }
            Some(AstSkip::Utf16) => self.utf16_paths.push(file.to_path_buf()),
            None => {}
        }
    }
}
