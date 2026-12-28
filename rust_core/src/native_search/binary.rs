use super::{
    build_matcher, detect_binary_prefix, NativeOutputTarget, NativeSearchConfig,
    BINARY_DETECTION_PREFIX_BYTES,
};
use anyhow::{Context, Result};
use encoding_rs_io::{DecodeReaderBytes, DecodeReaderBytesBuilder};
use grep_matcher::Matcher as _;
use grep_regex::RegexMatcher;
use grep_searcher::sinks::Bytes;
use std::io::Write;
use std::path::Path;

pub(super) const MAX_BINARY_PROBE_BYTES: u64 = 64 * 1024 * 1024;

fn open_binary_candidate(path: &Path) -> Result<std::fs::File> {
    crate::search_file_open::open_native_search_file(path)
        .with_context(|| format!("failed to open binary candidate {}", path.display()))
}

/// Reads a file with a byte order mark as UTF-8 and passes other bytes through. These are
/// grep-searcher's decoder settings, so an index sees the text a search without one sees.
pub(crate) fn bom_decoded<R: std::io::Read>(reader: R) -> DecodeReaderBytes<R, Vec<u8>> {
    DecodeReaderBytesBuilder::new()
        .utf8_passthru(true)
        .strip_bom(true)
        .bom_override(true)
        .bom_sniffing(true)
        .build(reader)
}

/// The byte order marks `bom_decoded` acts on: UTF-8, UTF-16 LE and UTF-16 BE.
pub(crate) fn has_bom(prefix: &[u8]) -> bool {
    prefix.starts_with(b"\xEF\xBB\xBF")
        || prefix.starts_with(b"\xFF\xFE")
        || prefix.starts_with(b"\xFE\xFF")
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
    bom_decoded(open_binary_candidate(path)?)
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

fn is_valid_pre_cutoff_span(span: grep_matcher::Match, orig_len: usize) -> bool {
    // end() is exclusive, so nonempty matches ending at orig_len stay pre-cutoff, unlike orig_len..orig_len or > orig_len.
    span.end() < orig_len || (span.start() < span.end() && span.end() == orig_len)
}

fn binary_probe_readers_match_pattern_with_limit<P: std::io::Read, C: std::io::Read>(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    probe_reader: P,
    mut continuation_reader: C,
    has_more_after_limit: bool,
    max_probe_bytes: u64,
    context_label: &str,
) -> Result<bool> {
    if config.max_count == Some(0) {
        return Ok(false);
    }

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

    struct BinaryMatchProbeSink {
        max_probe_bytes: u64,
        terminator: u8,
        matched: bool,
        boundary_record: Option<Vec<u8>>,
    }

    impl grep_searcher::Sink for BinaryMatchProbeSink {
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
                self.boundary_record = Some(bytes.to_vec());
                return Ok(false);
            }
            self.matched = true;
            Ok(false)
        }
    }

    let mut sink = BinaryMatchProbeSink {
        max_probe_bytes,
        terminator,
        matched: false,
        boundary_record: None,
    };
    searcher
        .search_reader(matcher, probe_reader, &mut sink)
        .with_context(|| format!("failed to match {context_label}"))?;
    if sink.matched {
        return Ok(true);
    }
    if let Some(mut boundary_bytes) = sink.boundary_record {
        let mut next = [0u8; 2];
        let mut read_len = 0usize;
        while read_len < next.len() {
            let n = continuation_reader
                .read(&mut next[read_len..])
                .with_context(|| format!("failed to probe boundary bytes for {context_label}"))?;
            if n == 0 {
                break;
            }
            read_len += n;
        }
        let ended_with_cr = boundary_bytes.ends_with(b"\r");
        let genuine_eof = read_len == 0 && !has_more_after_limit;
        let genuine_terminator = genuine_eof
            || (read_len >= 1 && next[0] == terminator)
            || (config.crlf
                && ((ended_with_cr && read_len >= 1 && next[0] == b'\n')
                    || (read_len >= 2 && next[0] == b'\r' && next[1] == b'\n')));
        if genuine_terminator {
            return Ok(true);
        }
        if !config.invert_match {
            let orig_len = boundary_bytes.len();
            if read_len >= 1 {
                boundary_bytes.push(next[0]);
            }
            let mut valid_pre_cutoff = false;
            if let Some(span) = matcher
                .find_at(&boundary_bytes, 0)
                .with_context(|| format!("failed to verify boundary match for {context_label}"))?
            {
                let span_valid = if read_len >= 1 {
                    is_valid_pre_cutoff_span(span, orig_len)
                } else {
                    span.end() < orig_len
                };
                if span_valid {
                    valid_pre_cutoff = true;
                } else if read_len >= 1 && span.start() == 0 && orig_len > 1 {
                    valid_pre_cutoff = matcher
                        .find_at(&boundary_bytes, 1)
                        .with_context(|| {
                            format!("failed to verify boundary match for {context_label}")
                        })?
                        .is_some_and(|next_span| is_valid_pre_cutoff_span(next_span, orig_len));
                }
            }
            return Ok(valid_pre_cutoff);
        }
    }
    Ok(false)
}

pub(super) fn binary_bytes_match_pattern_with_limit(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    prefix_bytes: &[u8],
    has_more_after_limit: bool,
    max_probe_bytes: usize,
) -> Result<bool> {
    let probe_len = prefix_bytes.len().min(max_probe_bytes);
    let probe_bytes = &prefix_bytes[..probe_len];
    let trailing_bytes = &prefix_bytes[probe_len..];
    binary_probe_readers_match_pattern_with_limit(
        config,
        matcher,
        std::io::Cursor::new(probe_bytes),
        std::io::Cursor::new(trailing_bytes),
        has_more_after_limit,
        probe_len as u64,
        "binary stdin candidate",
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
    let label = format!("binary candidate {}", path.display());
    binary_probe_readers_match_pattern_with_limit(
        config,
        matcher,
        (&file).take(max_probe_bytes),
        &file,
        false,
        max_probe_bytes,
        &label,
    )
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
        crate::write_path_bytes(&mut bytes, path);
        bytes.extend_from_slice(b": ");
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

        // CRLF starting right at byte 16 must match marker$ under crlf=true.
        let crlf_at_cutoff = root.path().join("crlf_at_cutoff.bin");
        std::fs::write(&crlf_at_cutoff, b"\x00header\n12marker\r\nmore").unwrap();
        let crlf_cfg = NativeSearchConfig {
            pattern: "marker$".to_string(),
            crlf: true,
            ..NativeSearchConfig::default()
        };
        let crlf_matcher = build_matcher(&crlf_cfg).unwrap();
        assert!(
            binary_file_matches_pattern_with_limit(
                &crlf_cfg,
                &crlf_matcher,
                &crlf_at_cutoff,
                true,
                16
            )
            .unwrap(),
            "CRLF starting exactly at the probe cutoff must still match marker$"
        );

        // Artificial-EOF anchored alternative must not hide a valid pre-cutoff match.
        let alt_file = root.path().join("alt_cutoff.bin");
        std::fs::write(&alt_file, b"\x00\nprefixneedle..x\n").unwrap();
        let alt_cfg = NativeSearchConfig {
            pattern: "^prefix[^x]*$|needle".to_string(),
            ..NativeSearchConfig::default()
        };
        let alt_matcher = build_matcher(&alt_cfg).unwrap();
        assert!(
            binary_file_matches_pattern_with_limit(&alt_cfg, &alt_matcher, &alt_file, true, 16)
                .unwrap(),
            "artificial EOF on first alternative must not hide valid pre-cutoff needle match"
        );

        let alt_delayed = root.path().join("alt_delayed.bin");
        std::fs::write(&alt_delayed, b"\x00\nprefixneedle..zy\n").unwrap();
        let alt_delayed_cfg = NativeSearchConfig {
            pattern: "^prefix[^y]*$|needle".to_string(),
            ..NativeSearchConfig::default()
        };
        let alt_delayed_matcher = build_matcher(&alt_delayed_cfg).unwrap();
        assert!(binary_file_matches_pattern_with_limit(
            &alt_delayed_cfg,
            &alt_delayed_matcher,
            &alt_delayed,
            true,
            16
        )
        .unwrap());
    }

    #[test]
    fn bounded_binary_probe_accepts_unanchored_match_ending_at_cutoff() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("unanchored_at_cutoff.bin");
        std::fs::write(&path, b"\x00header\n12markerx\n").unwrap();

        for fixed_strings in [false, true] {
            let cfg = NativeSearchConfig {
                pattern: "marker".to_string(),
                fixed_strings,
                ..NativeSearchConfig::default()
            };
            let matcher = build_matcher(&cfg).unwrap();
            assert!(
                binary_file_matches_pattern_with_limit(&cfg, &matcher, &path, true, 16).unwrap(),
                "unanchored match ending at cutoff must be accepted (fixed_strings={fixed_strings})"
            );
        }

        // Fallback find_at(&boundary_bytes, 1) when an anchored alternative spans into next[0].
        let alt_cfg = NativeSearchConfig {
            pattern: "^12.*x|marker".to_string(),
            ..NativeSearchConfig::default()
        };
        let alt_matcher = build_matcher(&alt_cfg).unwrap();
        assert!(
            binary_file_matches_pattern_with_limit(&alt_cfg, &alt_matcher, &path, true, 16)
                .unwrap(),
            "fallback find_at(_, 1) must accept nonempty match ending at cutoff"
        );
    }

    #[test]
    fn bounded_binary_probe_preserves_word_boundary_and_anchor_controls() {
        let root = tempfile::tempdir().unwrap();
        let cases: &[(&str, &[u8], &str, bool)] = &[
            (
                "end_anchor_continued.bin",
                b"\x00header\n12markerx\n",
                "marker$",
                false,
            ),
            (
                "end_anchor_terminated.bin",
                b"\x00header\n12marker\nmore",
                "marker$",
                true,
            ),
            (
                "end_anchor_eof.bin",
                b"\x00header\n12marker",
                "marker$",
                true,
            ),
            (
                "word_boundary_continued.bin",
                b"\x00header\n12markerx\n",
                r"marker\b",
                false,
            ),
            (
                "word_boundary_punct.bin",
                b"\x00header\n12marker!\n",
                r"marker\b",
                true,
            ),
            (
                "zero_width_end_anchor.bin",
                b"\x00header_12markerx\n",
                "$",
                false,
            ),
            (
                "zero_width_start_anchor.bin",
                b"\x00header_12markerx\n",
                "^",
                true,
            ),
        ];

        for (filename, bytes, pattern, expected) in cases {
            let path = root.path().join(filename);
            std::fs::write(&path, bytes).unwrap();
            let cfg = NativeSearchConfig {
                pattern: (*pattern).to_string(),
                ..NativeSearchConfig::default()
            };
            let matcher = build_matcher(&cfg).unwrap();
            let actual =
                binary_file_matches_pattern_with_limit(&cfg, &matcher, &path, true, 16).unwrap();
            assert_eq!(
                actual, *expected,
                "case {filename} with pattern {pattern} mismatch"
            );
        }

        assert!(is_valid_pre_cutoff_span(grep_matcher::Match::new(0, 0), 8));
        assert!(is_valid_pre_cutoff_span(grep_matcher::Match::new(2, 8), 8));
        assert!(!is_valid_pre_cutoff_span(grep_matcher::Match::new(8, 8), 8));
        assert!(!is_valid_pre_cutoff_span(grep_matcher::Match::new(2, 9), 8));
    }

    #[test]
    fn binary_bytes_match_pattern_with_limit_handles_after_nul_and_cutoff_bounds() {
        let cfg = NativeSearchConfig {
            pattern: "needle".to_string(),
            ..NativeSearchConfig::default()
        };
        let matcher = build_matcher(&cfg).unwrap();
        assert!(
            binary_bytes_match_pattern_with_limit(&cfg, &matcher, b"\0needle\n", false, 64)
                .unwrap()
        );
        assert!(
            !binary_bytes_match_pattern_with_limit(&cfg, &matcher, b"\0other\n", false, 64)
                .unwrap()
        );

        let anchored_cfg = NativeSearchConfig {
            pattern: "marker$".to_string(),
            ..NativeSearchConfig::default()
        };
        let anchored_matcher = build_matcher(&anchored_cfg).unwrap();
        // Match continued past 16-byte cutoff ("12marker" + "x\n") must not match marker$.
        assert!(!binary_bytes_match_pattern_with_limit(
            &anchored_cfg,
            &anchored_matcher,
            b"\x00header\n12markerx\n",
            true,
            16,
        )
        .unwrap());
        // Exact 16-byte buffer with has_more_after_limit=true must not fabricate EOF for marker$.
        assert!(!binary_bytes_match_pattern_with_limit(
            &anchored_cfg,
            &anchored_matcher,
            b"\x00header\n12marker",
            true,
            16,
        )
        .unwrap());
        // Exact 16-byte buffer at genuine EOF (has_more_after_limit=false) must match marker$.
        assert!(binary_bytes_match_pattern_with_limit(
            &anchored_cfg,
            &anchored_matcher,
            b"\x00header\n12marker",
            false,
            16,
        )
        .unwrap());
    }

    #[test]
    fn c16_f07_binary_match_warning_preserves_raw_path_bytes() {
        let output = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
        let target = NativeOutputTarget::Buffer(std::sync::Arc::clone(&output));
        #[cfg(unix)]
        let path = {
            use std::ffi::OsStr;
            use std::os::unix::ffi::OsStrExt;
            Path::new(OsStr::from_bytes(b"bad-\xff-bin.dat"))
        };
        #[cfg(not(unix))]
        let path = Path::new("sample.dat");

        emit_binary_match_warning(&target, path, Some(5), false, true).unwrap();
        let actual = output.lock().unwrap().clone();
        #[cfg(unix)]
        let expected =
            b"bad-\xff-bin.dat: binary file matches (found \"\\0\" byte around offset 5)\n"
                .as_slice();
        #[cfg(not(unix))]
        let expected =
            b"sample.dat: binary file matches (found \"\\0\" byte around offset 5)\n".as_slice();
        assert_eq!(actual, expected);
    }
}
