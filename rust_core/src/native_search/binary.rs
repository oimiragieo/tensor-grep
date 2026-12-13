use super::{
    build_matcher, detect_binary_prefix, NativeOutputTarget, NativeSearchConfig,
    BINARY_DETECTION_PREFIX_BYTES,
};
use anyhow::{Context, Result};
use grep_matcher::Matcher as _;
use grep_regex::RegexMatcher;
use grep_searcher::sinks::Bytes;
use std::io::Write;
use std::path::Path;

const MAX_BINARY_PROBE_BYTES: u64 = 64 * 1024 * 1024;

fn open_binary_candidate(path: &Path) -> Result<std::fs::File> {
    crate::search_file_open::open_native_search_file(path)
        .with_context(|| format!("failed to open binary candidate {}", path.display()))
}

pub(crate) fn index_binary_matcher(
    pattern: &str,
    ignore_case: bool,
    fixed_strings: bool,
) -> Result<RegexMatcher> {
    build_matcher(&NativeSearchConfig {
        pattern: pattern.to_string(),
        ignore_case,
        fixed_strings,
        ..NativeSearchConfig::default()
    })
}

pub(crate) fn first_binary_nul_offset(path: &Path) -> Result<Option<u64>> {
    use std::io::Read;

    let mut prefix = Vec::with_capacity(BINARY_DETECTION_PREFIX_BYTES);
    open_binary_candidate(path)?
        .take(BINARY_DETECTION_PREFIX_BYTES as u64)
        .read_to_end(&mut prefix)
        .with_context(|| format!("failed to read binary candidate {}", path.display()))?;
    Ok(detect_binary_prefix(
        &NativeSearchConfig::default(),
        &prefix,
    ))
}

pub(crate) fn native_binary_nul_offset(matcher: &RegexMatcher, path: &Path) -> Result<Option<u64>> {
    let config = NativeSearchConfig::default();
    let mut searcher = super::build_searcher(&config, true);
    let mut sink = super::BinaryAwareSink::new(Bytes(|_, _| Ok(true)));
    let file = open_binary_candidate(path)?;
    searcher
        .search_file(matcher, &file, &mut sink)
        .with_context(|| {
            format!(
                "native binary detection search failed for {}",
                path.display()
            )
        })?;
    Ok(sink.binary_byte_offset())
}

pub(super) fn binary_file_matches_pattern_with_config(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    path: &Path,
    binary_detected: bool,
) -> Result<bool> {
    binary_file_matches_pattern_with_limit(
        config,
        matcher,
        path,
        binary_detected,
        MAX_BINARY_PROBE_BYTES,
    )
}

fn binary_file_matches_pattern_with_limit(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    path: &Path,
    binary_detected: bool,
    max_probe_bytes: u64,
) -> Result<bool> {
    if !binary_detected || config.max_count == Some(0) {
        return Ok(false);
    }

    use std::io::Read;

    let file = open_binary_candidate(path)?;
    let terminator = if config.null_data { b'\0' } else { b'\n' };

    let mut builder = grep_searcher::SearcherBuilder::new();
    builder
        .invert_match(config.invert_match)
        .binary_detection(grep_searcher::BinaryDetection::none())
        .line_number(false);
    if config.null_data {
        builder.line_terminator(grep_matcher::LineTerminator::byte(b'\0'));
    } else if config.crlf {
        builder.line_terminator(grep_matcher::LineTerminator::crlf());
    }
    let mut searcher = builder.build();

    struct BinaryMatchProbeSink<'a> {
        matcher: &'a RegexMatcher,
        invert_match: bool,
        max_probe_bytes: u64,
        terminator: u8,
        matched: bool,
        boundary_match: bool,
        boundary_ended_with_cr: bool,
    }

    impl grep_searcher::Sink for BinaryMatchProbeSink<'_> {
        type Error = std::io::Error;

        fn matched(
            &mut self,
            _searcher: &grep_searcher::Searcher,
            mat: &grep_searcher::SinkMatch<'_>,
        ) -> std::result::Result<bool, Self::Error> {
            let bytes = mat.bytes();
            let end_offset = mat
                .absolute_byte_offset()
                .saturating_add(bytes.len() as u64);
            if end_offset >= self.max_probe_bytes && !bytes.ends_with(&[self.terminator]) {
                if !self.invert_match {
                    let strictly_before_cutoff = self
                        .matcher
                        .find(bytes)
                        .map_err(std::io::Error::other)?
                        .is_some_and(|span| span.end() < bytes.len());
                    if strictly_before_cutoff {
                        self.matched = true;
                        return Ok(false);
                    }
                }
                self.boundary_match = true;
                self.boundary_ended_with_cr = bytes.ends_with(b"\r");
                return Ok(false);
            }
            self.matched = true;
            Ok(false)
        }
    }

    let mut sink = BinaryMatchProbeSink {
        matcher,
        invert_match: config.invert_match,
        max_probe_bytes,
        terminator,
        matched: false,
        boundary_match: false,
        boundary_ended_with_cr: false,
    };
    searcher
        .search_reader(matcher, (&file).take(max_probe_bytes), &mut sink)
        .with_context(|| format!("failed to match binary candidate {}", path.display()))?;
    if sink.matched {
        return Ok(true);
    }
    if sink.boundary_match {
        let mut next = [0u8; 1];
        let has_more = (&file)
            .read(&mut next)
            .with_context(|| format!("failed to probe boundary byte for {}", path.display()))?
            > 0;
        let split_crlf = config.crlf && sink.boundary_ended_with_cr && has_more && next[0] == b'\n';
        return Ok(!has_more || next[0] == terminator || split_crlf);
    }
    Ok(false)
}

pub(crate) fn binary_file_matches_pattern(
    matcher: &RegexMatcher,
    path: &Path,
    binary_detected: bool,
) -> Result<bool> {
    binary_file_matches_pattern_with_config(
        &NativeSearchConfig::default(),
        matcher,
        path,
        binary_detected,
    )
}

/// `with_filename` mirrors the SAME rule real `rg` uses for every other match line (and that
/// `NativeSearchConfig.with_filename`/`should_print_with_filename` already compute): shown
/// whenever more than one file is in play (a directory walk or multiple explicit paths) or
/// explicitly requested, omitted for a single explicit file. Verified against `rg.exe` 15.1.0:
/// `rg needle bin.dat` prints a bare notice, `rg needle bin.dat bin2.dat` prefixes each with
/// `"<path>: "`. Without this, multiple binary files hit during one walk previously produced
/// identical, unattributed notices with no way to tell which file each one was about (task
/// #263's first defect -- `path` used to be accepted and silently ignored, `_path`-prefixed).
pub(super) fn emit_binary_match_warning(
    output_target: &NativeOutputTarget,
    path: &Path,
    binary_byte_offset: Option<u64>,
    structured_output: bool,
    with_filename: bool,
) -> Result<()> {
    if structured_output {
        return Ok(());
    }

    let mut bytes = Vec::new();
    if with_filename {
        write!(bytes, "{}: ", path.display())?;
    }
    match binary_byte_offset {
        // `\\0` (not `/0`, task #263's second defect): real `rg` spells the NUL escape
        // `"\\0"`, verified via hexdump against `rg.exe` 15.1.0 -- `rg needle bin.dat` prints
        // `binary file matches (found "\\0" byte around offset 5)`. The previous `"/0"` spelling
        // was pinned by 4 stale sites (a golden e2e snapshot, `rust_backend.py`'s Python-side
        // twin, and 2 test assertions), all corrected alongside this fix.
        Some(offset) => writeln!(
            bytes,
            "binary file matches (found \"\\0\" byte around offset {offset})"
        )?,
        None => writeln!(bytes, "binary file matches")?,
    }
    output_target.write_all(&bytes)
}

pub fn emit_index_binary_match_warning(
    path: &Path,
    binary_byte_offset: u64,
    with_filename: bool,
) -> Result<()> {
    emit_binary_match_warning(
        &NativeOutputTarget::Stdout,
        path,
        Some(binary_byte_offset),
        false,
        with_filename,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_binary_candidate_keeps_anchored_open_error() {
        let root = tempfile::tempdir().unwrap();
        let error = open_binary_candidate(&root.path().join("missing")).unwrap_err();
        assert!(super::super::is_native_search_open_failure(&error));
    }

    #[test]
    fn positive_binary_probe_matches_start_and_end_anchored_records() {
        let root = tempfile::tempdir().unwrap();
        let bin_path = root.path().join("sample.bin");
        std::fs::write(&bin_path, b"\xff\xd8\x00header\nGoogle payload\ntrailer\n").unwrap();

        for (pattern, expected) in [("^Google", true), ("^NotHere", false), ("payload$", true)] {
            let config = NativeSearchConfig {
                pattern: pattern.to_string(),
                ..NativeSearchConfig::default()
            };
            let matcher = build_matcher(&config).unwrap();
            let matched =
                binary_file_matches_pattern_with_config(&config, &matcher, &bin_path, true)
                    .unwrap();
            assert_eq!(matched, expected, "pattern {pattern} mismatch");
        }

        let neg_path = root.path().join("negative.bin");
        std::fs::write(&neg_path, b"\x00header\nnot Google\n").unwrap();
        let config = NativeSearchConfig {
            pattern: "^Google".to_string(),
            ..NativeSearchConfig::default()
        };
        let matcher = build_matcher(&config).unwrap();
        let matched =
            binary_file_matches_pattern_with_config(&config, &matcher, &neg_path, true).unwrap();
        assert!(!matched, "mid-line Google must not match ^Google");
    }

    #[test]
    fn positive_binary_probe_honors_crlf_and_null_data_terminators() {
        let root = tempfile::tempdir().unwrap();

        let crlf_path = root.path().join("crlf.bin");
        std::fs::write(&crlf_path, b"\x00header\r\nGoogle\r\n").unwrap();
        let crlf_config = NativeSearchConfig {
            pattern: "^Google$".to_string(),
            crlf: true,
            ..NativeSearchConfig::default()
        };
        let crlf_matcher = build_matcher(&crlf_config).unwrap();
        assert!(binary_file_matches_pattern_with_config(
            &crlf_config,
            &crlf_matcher,
            &crlf_path,
            true
        )
        .unwrap());

        let nul_path = root.path().join("nul.bin");
        std::fs::write(&nul_path, b"header\0Google\0").unwrap();
        let nul_config = NativeSearchConfig {
            pattern: "^Google$".to_string(),
            null_data: true,
            ..NativeSearchConfig::default()
        };
        let nul_matcher = build_matcher(&nul_config).unwrap();
        assert!(binary_file_matches_pattern_with_config(
            &nul_config,
            &nul_matcher,
            &nul_path,
            true
        )
        .unwrap());
    }

    #[test]
    fn bounded_binary_probe_does_not_fabricate_end_of_record_at_cutoff() {
        let root = tempfile::tempdir().unwrap();

        // 16-byte cutoff falls right after "marker", while real record continues with "x\n".
        let continued = root.path().join("continued.bin");
        std::fs::write(&continued, b"\x00header\n12markerx\n").unwrap();
        let anchored_cfg = NativeSearchConfig {
            pattern: "marker$".to_string(),
            ..NativeSearchConfig::default()
        };
        let anchored_matcher = build_matcher(&anchored_cfg).unwrap();
        assert!(
            !binary_file_matches_pattern_with_limit(
                &anchored_cfg,
                &anchored_matcher,
                &continued,
                true,
                16
            )
            .unwrap(),
            "cutoff inside markerx must not fabricate a false end-of-record boundary"
        );

        // When byte 16 is the genuine '\n' terminator, marker$ must still match.
        let terminated = root.path().join("terminated.bin");
        std::fs::write(&terminated, b"\x00header\n12marker\nmore").unwrap();
        assert!(binary_file_matches_pattern_with_limit(
            &anchored_cfg,
            &anchored_matcher,
            &terminated,
            true,
            16
        )
        .unwrap());

        // When the file genuinely ends at byte 16 without trailing newline, marker$ matches.
        let exact_eof = root.path().join("exact_eof.bin");
        std::fs::write(&exact_eof, b"\x00header\n12marker").unwrap();
        assert!(binary_file_matches_pattern_with_limit(
            &anchored_cfg,
            &anchored_matcher,
            &exact_eof,
            true,
            16
        )
        .unwrap());

        // Unanchored match strictly before the cutoff in a newline-less binary file still matches.
        let newline_less = root.path().join("newline_less.bin");
        std::fs::write(&newline_less, b"\x00abneedle1234567890").unwrap();
        let unanchored_cfg = NativeSearchConfig {
            pattern: "needle".to_string(),
            ..NativeSearchConfig::default()
        };
        let unanchored_matcher = build_matcher(&unanchored_cfg).unwrap();
        assert!(binary_file_matches_pattern_with_limit(
            &unanchored_cfg,
            &unanchored_matcher,
            &newline_less,
            true,
            16
        )
        .unwrap());
    }
}
