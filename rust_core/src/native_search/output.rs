#![allow(unused_imports)]
use super::*;

struct StructuredCollectSink<'a> {
    config: &'a NativeSearchConfig,
    matcher: &'a RegexMatcher,
    path: PathBuf,
    matches: Vec<NativeSearchMatch>,
    match_count: usize,
    stop_on_first_match: bool,
}

impl<'a> StructuredCollectSink<'a> {
    fn new(
        config: &'a NativeSearchConfig,
        matcher: &'a RegexMatcher,
        path: PathBuf,
        stop_on_first_match: bool,
    ) -> Self {
        Self {
            config,
            matcher,
            path,
            matches: Vec::new(),
            match_count: 0,
            stop_on_first_match,
        }
    }
}

impl Sink for StructuredCollectSink<'_> {
    type Error = io::Error;

    fn matched(&mut self, _searcher: &Searcher, mat: &SinkMatch<'_>) -> Result<bool, Self::Error> {
        let line_number = mat.line_number();
        let trimmed_line = strip_native_line_terminator_for_config(self.config, mat.bytes());
        if self.config.only_matching && !self.config.invert_match {
            let start_len = self.matches.len();
            if let Some(replacement) = self.config.replace.as_deref() {
                if std::str::from_utf8(trimmed_line).is_ok() {
                    let mut caps = self
                        .matcher
                        .new_captures()
                        .map_err(|err| io::Error::other(err.to_string()))?;
                    self.matcher
                        .captures_iter(trimmed_line, &mut caps, |caps| {
                            let mut dst = Vec::new();
                            caps.interpolate(
                                |name| self.matcher.capture_index(name),
                                trimmed_line,
                                replacement.as_bytes(),
                                &mut dst,
                            );
                            let match_span =
                                caps.get(0).map(|matched| (matched.start(), matched.end()));
                            self.matches.push(NativeSearchMatch {
                                path: self.path.clone(),
                                line_number,
                                raw: dst,
                                is_context: false,
                                pre_replace_raw: Some(trimmed_line.to_vec()),
                                match_span,
                            });
                            true
                        })
                        .map_err(|err| io::Error::other(err.to_string()))?;
                } else {
                    self.matcher
                        .find_iter(trimmed_line, |m| {
                            self.matches.push(NativeSearchMatch {
                                path: self.path.clone(),
                                line_number,
                                raw: trimmed_line[m.start()..m.end()].to_vec(),
                                is_context: false,
                                pre_replace_raw: Some(trimmed_line.to_vec()),
                                match_span: Some((m.start(), m.end())),
                            });
                            true
                        })
                        .map_err(|err| io::Error::other(err.to_string()))?;
                }
            } else {
                self.matcher
                    .find_iter(trimmed_line, |m| {
                        self.matches.push(NativeSearchMatch {
                            path: self.path.clone(),
                            line_number,
                            raw: trimmed_line[m.start()..m.end()].to_vec(),
                            is_context: false,
                            pre_replace_raw: Some(trimmed_line.to_vec()),
                            match_span: Some((m.start(), m.end())),
                        });
                        true
                    })
                    .map_err(|err| io::Error::other(err.to_string()))?;
            }
            let emitted_spans = self.matches.len().saturating_sub(start_len);
            if emitted_spans > 0 {
                let delta = if self.config.count_only_occurrences {
                    emitted_spans
                } else {
                    1
                };
                self.match_count = self.match_count.saturating_add(delta);
            }
        } else {
            let rendered_bytes = render_native_matched_line_bytes_with_matcher(
                self.matcher,
                self.config.replace.as_deref(),
                trimmed_line,
            )
            .map_err(sink_io_error)?
            .into_owned();
            self.matches.push(NativeSearchMatch {
                path: self.path.clone(),
                line_number,
                raw: rendered_bytes,
                is_context: false,
                pre_replace_raw: self.config.replace.as_ref().map(|_| trimmed_line.to_vec()),
                match_span: None,
            });
            self.match_count = self.match_count.saturating_add(1);
        }
        Ok(!self.stop_on_first_match || self.match_count == 0)
    }

    fn context(
        &mut self,
        _searcher: &Searcher,
        context: &SinkContext<'_>,
    ) -> Result<bool, Self::Error> {
        if (self.config.before_context > 0 || self.config.after_context > 0)
            && matches!(
                context.kind(),
                grep_searcher::SinkContextKind::Before | grep_searcher::SinkContextKind::After
            )
        {
            let trimmed_line =
                strip_native_line_terminator_for_config(self.config, context.bytes());
            self.matches.push(NativeSearchMatch {
                path: self.path.clone(),
                line_number: context.line_number(),
                raw: trimmed_line.to_vec(),
                is_context: true,
                pre_replace_raw: None,
                match_span: None,
            });
        }
        Ok(true)
    }
}

pub(super) fn search_file_collect_matches_with_searcher(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    path: &Path,
    searcher: &mut Searcher,
) -> Result<FileSearchResult> {
    let stop_on_first_match =
        config.quiet && !config.json && !config.ndjson && !config.collect_structured_matches;
    let mut sink = BinaryAwareSink::new(StructuredCollectSink::new(
        config,
        matcher,
        path.to_path_buf(),
        stop_on_first_match,
    ));
    search_opened_path(searcher, matcher, path, &mut sink, "native search failed")?;

    let binary_detected = sink.saw_binary();
    let binary_byte_offset = sink.binary_byte_offset();
    let binary_match_detected =
        binary_file_matches_pattern_with_config(config, matcher, path, binary_detected)?;
    let inner = sink.into_inner();
    let (matches, match_count) = if binary_detected {
        (Vec::new(), 0)
    } else {
        (inner.matches, inner.match_count)
    };

    Ok(FileSearchResult {
        match_count,
        matches,
        binary_detected,
        binary_match_detected,
        binary_byte_offset,
    })
}

pub(super) fn search_file_ndjson_with_searcher(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    path: &Path,
    searcher: &mut Searcher,
) -> Result<FileSearchResult> {
    let result = search_file_collect_matches_with_searcher(config, matcher, path, searcher)?;
    if !result.binary_detected {
        let search_path = display_search_path_for_config(config);
        for matched in &result.matches {
            emit_ndjson_match(config, &search_path, matched).with_context(|| {
                format!(
                    "failed to write native NDJSON output for {}",
                    path.display()
                )
            })?;
        }
    }
    Ok(result)
}

#[cfg(test)]
pub(super) fn search_file_count_with_searcher(
    matcher: &RegexMatcher,
    path: &Path,
    searcher: &mut Searcher,
) -> Result<FileSearchResult> {
    search_file_count_with_config_and_searcher(
        &NativeSearchConfig::default(),
        matcher,
        path,
        searcher,
    )
}

fn count_line_occurrences(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    line: &[u8],
) -> io::Result<usize> {
    let trimmed_line = strip_native_line_terminator_for_config(config, line);
    let mut occurrences = 0usize;
    matcher
        .find_iter(trimmed_line, |_| {
            occurrences = occurrences.saturating_add(1);
            true
        })
        .map_err(|err| io::Error::other(err.to_string()))?;
    Ok(occurrences)
}

pub(super) fn search_file_count_with_config_and_searcher(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    path: &Path,
    searcher: &mut Searcher,
) -> Result<FileSearchResult> {
    let mut match_count = 0usize;
    let count_occurrences = config.only_matching && !config.invert_match;
    let mut sink = BinaryAwareSink::new(Bytes(|_, line| {
        let delta = if count_occurrences {
            count_line_occurrences(config, matcher, line)?
        } else {
            1
        };
        match_count = match_count.saturating_add(delta);
        Ok(true)
    }));
    search_opened_path(
        searcher,
        matcher,
        path,
        &mut sink,
        "native count output search failed",
    )?;

    let binary_detected = sink.saw_binary();
    let binary_byte_offset = sink.binary_byte_offset();
    let binary_match_detected =
        binary_file_matches_pattern_with_config(config, matcher, path, binary_detected)?;
    if binary_detected {
        match_count = 0;
    }

    Ok(FileSearchResult {
        matches: Vec::new(),
        match_count,
        binary_detected,
        binary_match_detected,
        binary_byte_offset,
    })
}

pub(super) fn search_file_json(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    path: &Path,
) -> Result<FileSearchResult> {
    let mut searcher = build_searcher(config, true);
    search_file_collect_matches_with_searcher(config, matcher, path, &mut searcher)
}

pub(super) fn emit_count_output_from_matches(
    config: &NativeSearchConfig,
    path: &Path,
    count: usize,
) -> Result<()> {
    let mut bytes = Vec::new();
    append_count_output_bytes(&mut bytes, config, path, count)?;
    config.output_target.write_all(&bytes)
}

/// Like `rg -c`, prints nothing for a file without a match.
pub(super) fn append_count_output_bytes(
    bytes: &mut Vec<u8>,
    config: &NativeSearchConfig,
    path: &Path,
    count: usize,
) -> Result<()> {
    if count == 0 {
        return Ok(());
    }
    if config.with_filename {
        crate::write_path_bytes(bytes, path);
        writeln!(bytes, ":{count}")?;
    } else {
        writeln!(bytes, "{count}")?;
    }
    Ok(())
}

pub(super) fn can_stream_plain_matches(config: &NativeSearchConfig) -> bool {
    config.before_context == 0 && config.after_context == 0 && !config.only_matching
}

/// Writes a matched line to plain-text (non-JSON) output. `text` is the exact bytes to emit
/// for the line's content -- written raw via `extend_from_slice`, never through `Display`/
/// `write!`, so a genuine trailing `\r` (CRLF content) or non-UTF-8 byte survives byte-for-byte
/// instead of being re-encoded (task #266).
pub(super) fn append_standard_match_bytes(
    bytes: &mut Vec<u8>,
    config: &NativeSearchConfig,
    path: &Path,
    line_number: u64,
    text: &[u8],
) -> Result<()> {
    if config.with_filename && config.line_number {
        crate::write_path_bytes(bytes, path);
        write!(bytes, ":{line_number}:")?;
    } else if config.with_filename {
        crate::write_path_bytes(bytes, path);
        bytes.push(b':');
    } else if config.line_number {
        write!(bytes, "{line_number}:")?;
    }
    bytes.extend_from_slice(text);
    bytes.push(if config.null_data { b'\0' } else { b'\n' });
    Ok(())
}

pub(super) fn native_match_from_sink(
    path: &Path,
    mat: &SinkMatch<'_>,
    null_data: bool,
) -> NativeSearchMatch {
    let raw = if null_data {
        mat.bytes()
            .strip_suffix(b"\0")
            .unwrap_or(mat.bytes())
            .to_vec()
    } else {
        strip_native_line_terminator(mat.bytes()).to_vec()
    };
    NativeSearchMatch {
        path: path.to_path_buf(),
        line_number: mat.line_number(),
        raw,
        is_context: false,
        pre_replace_raw: None,
        match_span: None,
    }
}

/// Returns a lossless UTF-8 path string for structured JSON/NDJSON output, failing closed on
/// non-UTF-8 paths so distinct Unix filenames can never collapse via `to_string_lossy()`.
pub fn structured_output_path_str(path: &Path) -> Result<String> {
    path.to_str().map(str::to_owned).ok_or_else(|| {
        anyhow!(
            "cannot represent non-UTF-8 path in structured JSON/NDJSON output: {}",
            path.display()
        )
    })
}

pub(super) fn emit_json_matches(config: &NativeSearchConfig, stats: &SearchStats) -> Result<()> {
    let proof_fields = gpu_proof_fields(
        &config.requested_gpu_device_ids,
        config.routing_backend,
        config.sidecar_used,
    );
    let mut match_counts_by_raw_path: BTreeMap<&Path, usize> = BTreeMap::new();
    let mut seen_lines_by_file: std::collections::HashSet<(&Path, Option<u64>)> =
        std::collections::HashSet::new();
    for matched in &stats.matches {
        if matched.is_context {
            continue;
        }
        if !config.count_only_occurrences
            && matched.line_number.is_some()
            && !seen_lines_by_file.insert((matched.path.as_path(), matched.line_number))
        {
            continue;
        }
        *match_counts_by_raw_path
            .entry(matched.path.as_path())
            .or_insert(0) += 1;
    }
    let mut match_counts_by_file: BTreeMap<String, usize> = BTreeMap::new();
    for (raw_path, count) in match_counts_by_raw_path {
        let key = structured_output_path_str(&as_given(&config.linked_inputs, raw_path))?;
        match_counts_by_file.insert(key, count);
    }
    let matched_file_paths = match_counts_by_file.keys().cloned().collect::<Vec<_>>();
    let (path_was_defaulted, scope_note) = if config.read_stdin {
        (None, None)
    } else {
        defaulted_scope_fields(
            config.path_was_implicit,
            stats.total_matches.saturating_add(stats.binary_match_files),
        )
    };
    let payload = NativeJsonOutput {
        version: JSON_OUTPUT_VERSION,
        routing_backend: config.routing_backend,
        routing_reason: config.routing_reason,
        sidecar_used: config.sidecar_used,
        requested_gpu_device_ids: config.requested_gpu_device_ids.clone(),
        routing_gpu_device_ids: Vec::new(),
        gpu_evidence_status: proof_fields.gpu_evidence_status,
        gpu_proof: proof_fields.gpu_proof,
        native_gpu_unavailable: proof_fields.native_gpu_unavailable,
        not_gpu_proof_reason: proof_fields.not_gpu_proof_reason,
        query: &config.pattern,
        path: display_search_path_for_config(config),
        total_files: stats.matched_files,
        total_matches: stats.total_matches,
        binary_match_files: (stats.binary_match_files > 0).then_some(stats.binary_match_files),
        matched_file_paths,
        match_counts_by_file,
        matches: stats
            .matches
            .iter()
            .map(|matched| native_match_to_json(matched, &config.linked_inputs))
            .collect::<Result<Vec<_>>>()?,
        // Task #276 slice B2. Emitted ONLY when the walk actually skipped something, so a
        // complete envelope stays byte-identical to every prior release.
        //
        // The class is `unreadable_path` and not one of the budget causes on purpose: a walk
        // error is the ONE value in the closed set that is NOT budget-remediable. No
        // `--max-repo-files` or `--deadline` value makes a permission-denied subtree readable,
        // and `docs/CONTRACTS.md` says so explicitly. Labelling it `scan_limit` or `deadline`
        // would hand the reader a knob that cannot help -- the wrong-knob defect #283 already
        // cost us once.
        result_incomplete: (stats.walk_errors > 0).then_some(true),
        incomplete_reason_class: (stats.walk_errors > 0).then_some("unreadable_path"),
        incomplete_paths_count: (stats.walk_errors > 0).then_some(stats.walk_errors),
        path_was_defaulted,
        scope_note,
    };

    let mut bytes = serde_json::to_vec(&payload)?;
    bytes.push(b'\n');
    config.output_target.write_all(&bytes)
}

pub(super) fn emit_ndjson_match(
    config: &NativeSearchConfig,
    search_path: &str,
    matched: &NativeSearchMatch,
) -> Result<()> {
    let mut bytes = Vec::new();
    append_ndjson_match_bytes(&mut bytes, config, search_path, matched)?;
    config.output_target.write_all(&bytes)
}

pub(super) fn append_ndjson_match_bytes(
    bytes: &mut Vec<u8>,
    config: &NativeSearchConfig,
    search_path: &str,
    matched: &NativeSearchMatch,
) -> Result<()> {
    let line = native_match_line_number(matched)?;
    let file = structured_output_path_str(&as_given(&config.linked_inputs, &matched.path))?;
    let proof_fields = gpu_proof_fields(
        &config.requested_gpu_device_ids,
        config.routing_backend,
        config.sidecar_used,
    );
    let (text, text_bytes) = native_json_text_fields(&matched.raw);
    let payload = NativeNdjsonMatch {
        version: JSON_OUTPUT_VERSION,
        routing_backend: config.routing_backend,
        routing_reason: config.routing_reason,
        sidecar_used: config.sidecar_used,
        requested_gpu_device_ids: config.requested_gpu_device_ids.clone(),
        routing_gpu_device_ids: Vec::new(),
        gpu_evidence_status: proof_fields.gpu_evidence_status,
        gpu_proof: proof_fields.gpu_proof,
        native_gpu_unavailable: proof_fields.native_gpu_unavailable,
        not_gpu_proof_reason: proof_fields.not_gpu_proof_reason,
        query: &config.pattern,
        path: search_path,
        file: &file,
        line,
        text,
        bytes: text_bytes,
        kind: matched.is_context.then_some("context"),
    };

    let mut encoded = serde_json::to_vec(&payload)?;
    encoded.push(b'\n');
    bytes.extend_from_slice(&encoded);
    Ok(())
}

pub(super) fn native_match_to_json(
    matched: &NativeSearchMatch,
    linked: &BTreeMap<PathBuf, (usize, PathBuf)>,
) -> Result<NativeJsonMatch> {
    let (text, bytes) = native_json_text_fields(&matched.raw);
    Ok(NativeJsonMatch {
        file: structured_output_path_str(&as_given(linked, &matched.path))?,
        line: native_match_line_number(matched)?,
        text: text.map(str::to_string),
        bytes,
        kind: matched.is_context.then_some("context"),
    })
}

pub(super) fn native_match_line_number(matched: &NativeSearchMatch) -> Result<usize> {
    let line_number = matched
        .line_number
        .ok_or_else(|| anyhow!("native search match missing line number"))?;
    usize::try_from(line_number).context("native search line number overflowed usize")
}

pub(super) fn display_search_path_for_config(config: &NativeSearchConfig) -> String {
    if config.paths.is_empty() && config.read_stdin {
        "<stdin>".to_string()
    } else {
        display_search_path(&config.paths)
    }
}

pub(super) fn display_search_path(paths: &[PathBuf]) -> String {
    paths
        .iter()
        .map(|path| path.display().to_string())
        .collect::<Vec<_>>()
        .join(",")
}

fn render_stdin_match(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    stdin_path: &Path,
    line_number: u64,
    line: &[u8],
) -> io::Result<NativeSearchMatch> {
    let trimmed_line = strip_native_line_terminator_for_config(config, line);
    let rendered_bytes = render_native_matched_line_bytes_with_matcher(
        matcher,
        config.replace.as_deref(),
        trimmed_line,
    )
    .map_err(sink_io_error)?
    .into_owned();
    Ok(NativeSearchMatch {
        path: stdin_path.to_path_buf(),
        line_number: Some(line_number),
        raw: rendered_bytes,
        is_context: false,
        pre_replace_raw: None,
        match_span: None,
    })
}

struct ProbeCapturingReader<R> {
    inner: R,
    captured: Vec<u8>,
    max_capture_bytes: usize,
}

impl<R: io::Read> ProbeCapturingReader<R> {
    fn new(inner: R, max_capture_bytes: usize) -> Self {
        Self {
            inner,
            captured: Vec::new(),
            max_capture_bytes,
        }
    }

    fn into_inner(self) -> (R, Vec<u8>) {
        (self.inner, self.captured)
    }
}

impl<R: io::Read> io::Read for ProbeCapturingReader<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.inner.read(buf)?;
        if n > 0 && self.captured.len() < self.max_capture_bytes {
            let remaining = self.max_capture_bytes - self.captured.len();
            let to_copy = n.min(remaining);
            self.captured.extend_from_slice(&buf[..to_copy]);
        }
        Ok(n)
    }
}

fn stdin_binary_match_detected<R: io::Read>(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    capturing_reader: ProbeCapturingReader<R>,
    binary_detected: bool,
    matched_lines: usize,
) -> Result<bool> {
    if !binary_detected || config.text {
        return Ok(false);
    }
    if matched_lines > 0 {
        return Ok(true);
    }
    let max_probe_bytes = super::binary::MAX_BINARY_PROBE_BYTES as usize;
    let capture_limit = max_probe_bytes.saturating_add(1);
    let (inner, mut captured) = capturing_reader.into_inner();
    let remaining = capture_limit.saturating_sub(captured.len());
    if remaining > 0 {
        inner
            .take(remaining as u64)
            .read_to_end(&mut captured)
            .context("failed to read bounded binary stdin probe")?;
    }
    let has_more_after_limit = captured.len() > max_probe_bytes;
    super::binary::binary_bytes_match_pattern_with_limit(
        config,
        matcher,
        &captured,
        has_more_after_limit,
        max_probe_bytes,
    )
}

pub(super) fn search_stdin_reader<R: io::Read>(
    config: &NativeSearchConfig,
    matcher: &RegexMatcher,
    reader: R,
) -> Result<FileSearchResult> {
    let stdin_path = Path::new("<stdin>");
    let capture_limit = if config.text || config.null_data {
        0
    } else {
        (super::binary::MAX_BINARY_PROBE_BYTES as usize).saturating_add(1)
    };
    let mut capturing_reader = ProbeCapturingReader::new(reader, capture_limit);

    if config.count {
        let mut searcher = build_searcher(config, true);
        let mut match_count = 0usize;
        let count_occurrences = config.only_matching && !config.invert_match;
        let mut sink = BinaryAwareSink::new(Bytes(|_, line| {
            let delta = if count_occurrences {
                count_line_occurrences(config, matcher, line)?
            } else {
                1
            };
            match_count = match_count.saturating_add(delta);
            Ok(true)
        }));
        searcher
            .search_reader(matcher, &mut capturing_reader, &mut sink)
            .context("native count output search failed for <stdin>")?;
        let binary_detected = sink.saw_binary();
        let binary_byte_offset = sink.binary_byte_offset();
        let binary_match_detected = stdin_binary_match_detected(
            config,
            matcher,
            capturing_reader,
            binary_detected,
            match_count,
        )?;
        if binary_detected {
            match_count = 0;
        }
        return Ok(FileSearchResult {
            matches: Vec::new(),
            match_count,
            binary_detected,
            binary_match_detected,
            binary_byte_offset,
        });
    }

    if config.json || config.quiet || config.ndjson || config.collect_structured_matches {
        let mut searcher = build_searcher(config, true);
        let stop_on_first_match =
            config.quiet && !config.json && !config.ndjson && !config.collect_structured_matches;
        let mut sink = BinaryAwareSink::new(StructuredCollectSink::new(
            config,
            matcher,
            stdin_path.to_path_buf(),
            stop_on_first_match,
        ));
        searcher
            .search_reader(matcher, &mut capturing_reader, &mut sink)
            .context("native search failed for <stdin>")?;
        let binary_detected = sink.saw_binary();
        let binary_byte_offset = sink.binary_byte_offset();
        let inner = sink.into_inner();
        let binary_match_detected = stdin_binary_match_detected(
            config,
            matcher,
            capturing_reader,
            binary_detected,
            inner.match_count,
        )?;
        let (matches, match_count) = if binary_detected {
            (Vec::new(), 0)
        } else {
            if config.ndjson && !config.collect_structured_matches {
                let search_path = display_search_path_for_config(config);
                for matched in &inner.matches {
                    emit_ndjson_match(config, &search_path, matched)
                        .context("failed to write native NDJSON output for <stdin>")?;
                }
            }
            (inner.matches, inner.match_count)
        };
        return Ok(FileSearchResult {
            match_count,
            matches,
            binary_detected,
            binary_match_detected,
            binary_byte_offset,
        });
    }

    if can_stream_plain_matches(config) {
        let retain_matches = matches!(config.output_target, NativeOutputTarget::Buffer(_));
        let mut matches = Vec::new();
        let mut match_count = 0usize;
        let mut pending_output = Vec::with_capacity(STREAMING_OUTPUT_FLUSH_BYTES);
        let mut searcher = build_searcher(config, true);
        let mut sink = BinaryAwareSink::new(Bytes(|line_number, line| {
            let matched = render_stdin_match(config, matcher, stdin_path, line_number, line)?;
            append_standard_match_bytes(
                &mut pending_output,
                config,
                stdin_path,
                line_number,
                &matched.raw,
            )
            .map_err(sink_io_error)?;
            if pending_output.len() >= STREAMING_OUTPUT_FLUSH_BYTES {
                config
                    .output_target
                    .write_all(&pending_output)
                    .map_err(|err| io::Error::other(err.to_string()))?;
                pending_output.clear();
            }
            match_count = match_count.saturating_add(1);
            if retain_matches {
                matches.push(matched);
            }
            Ok(true)
        }));
        searcher
            .search_reader(matcher, &mut capturing_reader, &mut sink)
            .context("native standard output search failed for <stdin>")?;
        let binary_detected = sink.saw_binary();
        let binary_byte_offset = sink.binary_byte_offset();
        let binary_match_detected = stdin_binary_match_detected(
            config,
            matcher,
            capturing_reader,
            binary_detected,
            match_count,
        )?;
        if binary_detected {
            matches.clear();
            match_count = 0;
            pending_output.clear();
        } else if !pending_output.is_empty() {
            config.output_target.write_all(&pending_output)?;
        }
        return Ok(FileSearchResult {
            matches,
            match_count,
            binary_detected,
            binary_match_detected,
            binary_byte_offset,
        });
    }

    let retain_matches = matches!(config.output_target, NativeOutputTarget::Buffer(_));
    let writer = AtomicLineWriter::new(config.output_target.clone());
    let mut builder = StandardBuilder::new();
    builder.path(config.with_filename);
    builder.only_matching(config.only_matching);
    if let Some(replace) = &config.replace {
        builder.replacement(Some(replace.as_bytes().to_vec()));
    }
    let mut printer = builder.build_no_color(writer);
    let mut searcher = build_searcher(config, config.line_number);
    let mut sink = BinaryAwareSink::new(CollectingSink::new_with_retention(
        printer.sink_with_path(matcher, stdin_path),
        stdin_path.to_path_buf(),
        config.null_data,
        retain_matches,
    ));
    searcher
        .search_reader(matcher, &mut capturing_reader, &mut sink)
        .context("native standard output search failed for <stdin>")?;
    let binary_detected = sink.saw_binary();
    let binary_byte_offset = sink.binary_byte_offset();
    let collecting = sink.into_inner();
    let matched_lines = collecting.match_count();
    let matches = collecting.into_matches();
    printer.get_mut().get_mut().finish()?;
    let binary_match_detected = stdin_binary_match_detected(
        config,
        matcher,
        capturing_reader,
        binary_detected,
        matched_lines,
    )?;
    let (matches, match_count) = if binary_detected {
        (Vec::new(), 0)
    } else {
        (matches, matched_lines)
    };
    Ok(FileSearchResult {
        match_count,
        matches,
        binary_detected,
        binary_match_detected,
        binary_byte_offset,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[derive(Default)]
    struct SpyWriter {
        chunks: Vec<Vec<u8>>,
    }

    impl io::Write for SpyWriter {
        fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
            self.chunks.push(buf.to_vec());
            Ok(buf.len())
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn search_stdin_reader_flushes_plain_output_incrementally_above_64kib() {
        let spy = Arc::new(Mutex::new(SpyWriter::default()));
        let config = NativeSearchConfig {
            pattern: "needle".to_string(),
            read_stdin: true,
            output_target: NativeOutputTarget::Writer(
                Arc::clone(&spy) as Arc<Mutex<dyn io::Write + Send>>
            ),
            ..NativeSearchConfig::default()
        };
        let matcher = build_matcher(&config).unwrap();
        let line = format!("needle {}\n", "x".repeat(120));
        let input = line.repeat(1000).into_bytes();
        assert!(input.len() > STREAMING_OUTPUT_FLUSH_BYTES);

        let result = search_stdin_reader(&config, &matcher, Cursor::new(input)).unwrap();
        assert_eq!(result.match_count, 1000);

        let guard = spy.lock().unwrap();
        assert!(
            guard.chunks.len() > 1,
            "expected incremental flushes (>1 write call), got {} write(s)",
            guard.chunks.len()
        );
        let total_written: usize = guard.chunks.iter().map(Vec::len).sum();
        assert!(total_written > STREAMING_OUTPUT_FLUSH_BYTES);
    }

    #[test]
    fn run_native_search_stdin_context_streams_incrementally_without_whole_stream_buffering() {
        let spy = Arc::new(Mutex::new(SpyWriter::default()));
        let config = NativeSearchConfig {
            pattern: "needle".to_string(),
            read_stdin: true,
            after_context: 1,
            output_target: NativeOutputTarget::Writer(
                Arc::clone(&spy) as Arc<Mutex<dyn io::Write + Send>>
            ),
            ..NativeSearchConfig::default()
        };
        let matcher = build_matcher(&config).unwrap();
        let block = format!(
            "needle {}\ncontext {}\nother\n",
            "a".repeat(120),
            "b".repeat(120)
        );
        let input = block.repeat(600).into_bytes();
        let mut emitted_stream_output = false;

        let stats = run_native_search_stdin(
            &config,
            &matcher,
            Cursor::new(input),
            &mut emitted_stream_output,
        )
        .unwrap();
        assert_eq!(stats.total_matches, 600);

        let guard = spy.lock().unwrap();
        assert!(
            guard.chunks.len() > 1,
            "expected incremental streaming writes in context mode, got {} write(s)",
            guard.chunks.len()
        );
    }

    #[test]
    fn probe_capturing_reader_caps_captured_bytes_and_detects_post_nul_match() {
        let mut big = vec![b'a'; 1024];
        big[0] = 0;
        let mut reader = ProbeCapturingReader::new(Cursor::new(big), 128);
        let mut sink_buf = Vec::new();
        io::copy(&mut reader, &mut sink_buf).unwrap();
        let (_, captured) = reader.into_inner();
        assert_eq!(captured.len(), 128);

        let config = NativeSearchConfig {
            pattern: "needle".to_string(),
            read_stdin: true,
            ..NativeSearchConfig::default()
        };
        let matcher = build_matcher(&config).unwrap();
        let res = search_stdin_reader(&config, &matcher, Cursor::new(b"\0needle\n")).unwrap();
        assert!(res.binary_detected);
        assert!(res.binary_match_detected);

        let buffer = Arc::new(Mutex::new(Vec::new()));
        let quiet_config = NativeSearchConfig {
            pattern: "needle".to_string(),
            read_stdin: true,
            quiet: true,
            output_target: NativeOutputTarget::Buffer(Arc::clone(&buffer)),
            ..NativeSearchConfig::default()
        };
        let mut emitted = false;
        let quiet_stats = run_native_search_stdin(
            &quiet_config,
            &matcher,
            Cursor::new(b"\0needle\n"),
            &mut emitted,
        )
        .unwrap();
        assert_eq!(quiet_stats.binary_match_files, 1);
        assert!(
            buffer.lock().unwrap().is_empty(),
            "quiet mode must suppress binary match warning"
        );
    }

    #[cfg(unix)]
    #[test]
    fn structured_output_rejects_non_utf8_unix_paths_instead_of_collapsing() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let path_fe = PathBuf::from(OsStr::from_bytes(b"a\xfe.txt"));
        let path_ff = PathBuf::from(OsStr::from_bytes(b"a\xff.txt"));
        assert!(structured_output_path_str(&path_fe).is_err());
        assert!(structured_output_path_str(&path_ff).is_err());

        let buffer = Arc::new(Mutex::new(Vec::new()));
        let config = NativeSearchConfig {
            pattern: "needle".to_string(),
            json: true,
            output_target: NativeOutputTarget::Buffer(Arc::clone(&buffer)),
            ..NativeSearchConfig::default()
        };
        let stats = SearchStats {
            matched_files: 2,
            total_matches: 2,
            matches: vec![
                NativeSearchMatch {
                    path: path_fe.clone(),
                    line_number: Some(1),
                    raw: b"needle".to_vec(),
                    is_context: false,
                    pre_replace_raw: None,
                    match_span: None,
                },
                NativeSearchMatch {
                    path: path_ff,
                    line_number: Some(1),
                    raw: b"needle".to_vec(),
                    is_context: false,
                    pre_replace_raw: None,
                    match_span: None,
                },
            ],
            ..SearchStats::default()
        };
        let err = emit_json_matches(&config, &stats)
            .expect_err("non-UTF-8 Unix paths must fail closed in JSON output");
        assert!(
            err.to_string().contains("non-UTF-8"),
            "unexpected error: {err}"
        );
        let ndjson_err =
            append_ndjson_match_bytes(&mut Vec::new(), &config, ".", &stats.matches[0])
                .expect_err("non-UTF-8 Unix path must fail closed in NDJSON output");
        assert!(
            ndjson_err.to_string().contains("non-UTF-8"),
            "unexpected error: {ndjson_err}"
        );
    }
}
