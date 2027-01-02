use super::{IndexQueryResult, RegexCandidateSelection, TrigramIndex, MAX_INDEXED_FILE_BYTES};
use anyhow::{Context, Result};
use grep_regex::{ErrorKind, RegexMatcher, RegexMatcherBuilder};
use rayon::prelude::*;
use std::collections::{HashMap, HashSet};
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};

type IndexQueryOutput = (Vec<IndexQueryResult>, Vec<(PathBuf, u64)>);
type FileQueryMatches = (Vec<IndexQueryResult>, Option<(PathBuf, u64)>);

#[cfg(test)]
mod tests;

pub(crate) fn ascii_byte_has_non_ascii_simple_fold(byte: u8) -> bool {
    matches!(byte.to_ascii_lowercase(), b'k' | b's')
}

pub(crate) fn safe_prefilter_trigrams(literal: &[u8], ignore_case: bool) -> Option<Vec<[u8; 3]>> {
    // A literal that is not UTF-8, or holds U+FFFD, is not narrowed by postings.
    let Ok(text) = std::str::from_utf8(literal) else {
        return None;
    };
    if text.contains('\u{FFFD}') {
        return None;
    }
    if !ignore_case {
        if literal.len() < super::TRIGRAM_LEN {
            return None;
        }
        return Some(super::extract_trigrams(literal));
    }
    if !literal.is_ascii() || literal.len() < super::TRIGRAM_LEN {
        return None;
    }
    let safe_trigrams: Vec<[u8; 3]> = super::extract_trigrams(literal)
        .into_iter()
        .filter(|tri| !tri.iter().any(|&b| ascii_byte_has_non_ascii_simple_fold(b)))
        .collect();
    (!safe_trigrams.is_empty()).then_some(safe_trigrams)
}

pub(crate) fn fixed_string_prefilter_trigrams(
    pattern: &str,
    ignore_case: bool,
) -> Option<Vec<[u8; 3]>> {
    safe_prefilter_trigrams(pattern.as_bytes(), ignore_case)
}

/// The index is searched line by line, so a pattern that needs a line break is an error, as in rg.
fn refuse_line_break(pattern: &str, fixed_strings: bool) -> Result<()> {
    let built = RegexMatcherBuilder::new()
        .fixed_strings(fixed_strings)
        .line_terminator(Some(b'\n'))
        .build(pattern);
    match built {
        // The JSON answer shows only this text, not the cause.
        Err(error) if matches!(error.kind(), ErrorKind::NotAllowed(_)) => anyhow::bail!(
            "failed to compile index search pattern '{pattern}': {error}\n{}",
            crate::regex_hint::LINE_BREAK_HINT
        ),
        _ => Ok(()), // any other error is reported by the index matcher
    }
}

pub(crate) enum SearchMatcher {
    Fixed { needle: String },
    Regex(regex::bytes::Regex),
}

impl SearchMatcher {
    pub(crate) fn new(pattern: &str, ignore_case: bool, fixed_strings: bool) -> Result<Self> {
        refuse_line_break(pattern, fixed_strings)?;
        if fixed_strings && !ignore_case {
            return Ok(Self::Fixed {
                needle: pattern.to_string(),
            });
        }

        let regex_pattern = if fixed_strings {
            std::borrow::Cow::Owned(regex::escape(pattern))
        } else {
            std::borrow::Cow::Borrowed(pattern)
        };
        regex::bytes::RegexBuilder::new(&regex_pattern)
            .case_insensitive(ignore_case)
            .build()
            .context(format!(
                "failed to compile index search pattern '{pattern}'"
            ))
            .map(Self::Regex)
    }

    /// Takes the raw line, as a search without an index does: a lossy copy matches differently.
    fn is_match(&self, line: &[u8]) -> bool {
        match self {
            Self::Fixed { needle } => memchr::memmem::find(line, needle.as_bytes()).is_some(),
            Self::Regex(re) => re.is_match(line),
        }
    }
}

impl TrigramIndex {
    pub fn search(
        &self,
        pattern: &str,
        ignore_case: bool,
        fixed_strings: bool,
    ) -> Result<Vec<IndexQueryResult>> {
        self.search_with_binary_matches(pattern, ignore_case, fixed_strings)
            .map(|(matches, _)| matches)
    }

    /// Returns text matches and matching binary files with their first detected NUL offsets.
    /// The original `search` API remains the text-only `Vec<IndexQueryResult>` contract.
    pub fn search_with_binary_matches(
        &self,
        pattern: &str,
        ignore_case: bool,
        fixed_strings: bool,
    ) -> Result<IndexQueryOutput> {
        self.ensure_searchable()?;
        let selection = if fixed_strings {
            self.fixed_string_candidate_selection(pattern, ignore_case)?
        } else {
            self.regex_candidate_selection(pattern, ignore_case)?
        };

        // A path is canonical-root-relative in the index and dereferenced through the
        // canonical root here. `None` means scan every line, including oversized entries.
        let mut work: HashMap<PathBuf, Option<Vec<usize>>> = HashMap::new();
        match selection {
            RegexCandidateSelection::Indexed(candidates) => {
                for (path, line) in candidates {
                    match work.entry(path) {
                        std::collections::hash_map::Entry::Vacant(entry) => {
                            entry.insert(Some(vec![line]));
                        }
                        std::collections::hash_map::Entry::Occupied(mut entry) => {
                            if let Some(lines) = entry.get_mut() {
                                lines.push(line);
                            }
                        }
                    }
                }
                // Oversized files deliberately have no postings. Add them before an empty
                // posting result can be mistaken for a complete no-match answer.
                for entry in self
                    .files
                    .iter()
                    .filter(|entry| !entry.deleted && entry.size > MAX_INDEXED_FILE_BYTES)
                {
                    work.insert(self.deref_path(&entry.path), None);
                }
            }
            RegexCandidateSelection::FullScan => {
                for entry in self.files.iter().filter(|entry| !entry.deleted) {
                    work.insert(self.deref_path(&entry.path), None);
                }
            }
        }

        let matcher = SearchMatcher::new(pattern, ignore_case, fixed_strings)?;
        let binary_matcher =
            crate::native_search::index_binary_matcher(pattern, ignore_case, fixed_strings);
        let named_file = self.canonical_root.is_file();
        let mut files: Vec<_> = work.into_iter().collect();
        files.sort_by(|left, right| left.0.cmp(&right.0));
        let scanned: Vec<Result<FileQueryMatches>> = files
            .par_iter()
            .map(|(path, lines)| {
                let lines = lines.as_deref();
                collect_matches(path, lines, named_file, &matcher, &binary_matcher)
            })
            .collect();

        let mut matches = Vec::new();
        let mut binary_matches = Vec::new();
        for result in scanned {
            let (file_matches, binary_match) = result?;
            matches.extend(file_matches);
            binary_matches.extend(binary_match);
        }
        matches.sort_by(|left, right| left.file.cmp(&right.file).then(left.line.cmp(&right.line)));
        binary_matches.sort();
        binary_matches.dedup_by(|left, right| left.0 == right.0);
        Ok((matches, binary_matches))
    }
}

pub(crate) fn collect_matches(
    file: &Path,
    candidate_lines: Option<&[usize]>,
    named_file: bool,
    matcher: &SearchMatcher,
    binary_matcher: &Result<RegexMatcher>,
) -> Result<FileQueryMatches> {
    if let Some(offset) = crate::native_search::first_binary_nul_offset(file)? {
        let binary_matcher = binary_matcher
            .as_ref()
            .map_err(|err| anyhow::anyhow!("failed to compile binary search pattern: {err:#}"))?;
        let matches =
            crate::native_search::binary_file_matches_pattern(binary_matcher, file, true)?;
        return Ok((Vec::new(), matches.then(|| (file.to_path_buf(), offset))));
    }

    let candidate_lines: Option<HashSet<usize>> =
        candidate_lines.map(|lines| lines.iter().copied().collect());
    let mut reader = BufReader::new(crate::native_search::binary::bom_decoded(
        crate::search_file_open::open_native_search_file(file)?,
    ));
    let mut bytes = Vec::new();
    let mut line_number = 0usize;
    let mut results = Vec::new();
    let mut saw_late_nul = false;
    loop {
        bytes.clear();
        let read = reader
            .read_until(b'\n', &mut bytes)
            .with_context(|| format!("failed to read {}", file.display()))?;
        if read == 0 {
            break;
        }
        saw_late_nul |= bytes.contains(&0);
        line_number += 1;
        let terminated = bytes.last() == Some(&b'\n');
        if terminated {
            bytes.pop();
        }
        if candidate_lines
            .as_ref()
            .is_some_and(|lines| !lines.contains(&line_number))
        {
            continue;
        }
        if matcher.is_match(&bytes) {
            results.push(IndexQueryResult {
                file: file.to_path_buf(),
                line: line_number,
                text: String::from_utf8_lossy(&bytes).into_owned(),
            });
        }
    }
    // Like `named_file_config`: a file named on the command line is searched past a late NUL.
    if saw_late_nul && !named_file {
        if let Ok(binary_matcher) = binary_matcher.as_ref() {
            if let Some(offset) =
                crate::native_search::binary::native_binary_nul_offset(binary_matcher, file)?
            {
                let matches = crate::native_search::binary::binary_file_matches_pattern(
                    binary_matcher,
                    file,
                    true,
                )?;
                return Ok((Vec::new(), matches.then(|| (file.to_path_buf(), offset))));
            }
        }
    }
    Ok((results, None))
}
