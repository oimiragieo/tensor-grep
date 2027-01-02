//! What an AST search reports beside its matches.

use std::path::{Path, PathBuf};

/// At most five of the files, with control characters escaped.
fn five_names<'a>(paths: impl Iterator<Item = &'a PathBuf>) -> String {
    let named: Vec<String> = paths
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
    named.join(", ")
}

pub fn format_oversized_ast_warning(paths: &[PathBuf]) -> String {
    let mut sorted: Vec<&PathBuf> = paths.iter().collect();
    sorted.sort();
    let more = match paths.len().saturating_sub(5) {
        0 => String::new(),
        rest => format!(" and {rest} more"),
    };
    format!(
        "tg: skipped {} AST source file(s) exceeding 100 MiB size limit: {}{more}",
        paths.len(),
        five_names(sorted.into_iter())
    )
}

/// Names at most five of the files, with control characters escaped.
pub fn format_utf16_ast_warning(paths: &[PathBuf]) -> String {
    format!(
        "tg: {} UTF-16 source file(s) were not searched (e.g. {}); re-encode them as UTF-8 or exclude them from PATH",
        paths.len(),
        five_names(paths.iter())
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_oversized_warning_names_five_files_with_controls_escaped() {
        let paths: Vec<PathBuf> = ["g", "f", "e", "d", "c", "b", "a\nz"]
            .iter()
            .map(PathBuf::from)
            .collect();
        assert_eq!(
            format_oversized_ast_warning(&paths),
            "tg: skipped 7 AST source file(s) exceeding 100 MiB size limit: \
             a\\nz, b, c, d, e and 2 more"
        );
    }
}
