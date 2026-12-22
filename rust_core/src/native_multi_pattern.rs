use super::{
    execute_native_search, exit_on_native_multi_pattern_ceiling_refusal, native_json_text_fields,
    native_search_config_path_display, NativeSearchConfig, SearchMatchJson,
};
use grep_matcher::Matcher as _;
use grep_regex::{RegexMatcher, RegexMatcherBuilder};
use std::sync::{Arc, Mutex};
use tensor_grep_rs::native_search::{
    effective_ignore_case_many_for_mode, run_native_fixed_multi_pattern_search_with_stats,
    structured_output_path_str, NativeOutputTarget,
};

fn sort_and_deduplicate_line_matches(matches: &mut Vec<SearchMatchJson>, only_matching: bool) {
    matches.sort_by(|left, right| {
        std::path::Path::new(&left.file)
            .cmp(std::path::Path::new(&right.file))
            .then(left.line.cmp(&right.line))
    });
    if !only_matching {
        matches.dedup_by(|left, right| {
            left.file == right.file && left.line == right.line && left.kind == right.kind
        });
    }
}

fn build_pattern_attribution_matchers(
    patterns: &[String],
    config: &NativeSearchConfig,
) -> anyhow::Result<Vec<RegexMatcher>> {
    let pattern_slices: Vec<&str> = patterns.iter().map(String::as_str).collect();
    let case_insensitive = effective_ignore_case_many_for_mode(
        &pattern_slices,
        config.ignore_case,
        config.smart_case,
        config.fixed_strings,
    );
    patterns
        .iter()
        .map(|pattern| {
            let mut builder = RegexMatcherBuilder::new();
            builder.case_insensitive(case_insensitive);
            builder.fixed_strings(config.fixed_strings);
            builder.word(config.word_boundary);
            if config.null_data {
                builder.line_terminator(Some(b'\0'));
            } else if config.crlf {
                builder.crlf(true);
            }
            builder.build(pattern).map_err(|err| anyhow::anyhow!(err))
        })
        .collect()
}

pub(super) fn collect_native_multi_pattern_matches(
    patterns: &[String],
    base_config: NativeSearchConfig,
) -> anyhow::Result<(Vec<SearchMatchJson>, Option<usize>, usize)> {
    let include_pattern_metadata = patterns.len() > 1;
    let json_output = base_config.json;
    let structured_output = json_output || base_config.ndjson;
    let refusal_path = native_search_config_path_display(&base_config.paths);
    let read_stdin = base_config.read_stdin
        || base_config
            .paths
            .iter()
            .any(|path| path == std::path::Path::new("-"));
    // Keep stdin searches on the single-pass RegexMatcher/search_stdin_reader path below so
    // stdin is never read twice (even if binary content would otherwise fall back from fast_path).
    let fast_path = if read_stdin {
        None
    } else {
        run_native_fixed_multi_pattern_search_with_stats(base_config.clone(), patterns).map_err(
            |err| exit_on_native_multi_pattern_ceiling_refusal(err, json_output, &refusal_path),
        )?
    };
    if let Some(result) = fast_path {
        return Ok((
            result
                .matches
                .into_iter()
                .map(|matched| {
                    let (text, bytes) = native_json_text_fields(&matched.raw);
                    Ok(SearchMatchJson {
                        file: structured_output_path_str(&matched.path)?,
                        line: matched.line_number as usize,
                        text: text.map(str::to_string),
                        bytes,
                        raw: matched.raw,
                        range: None,
                        meta_variables: None,
                        pattern_id: include_pattern_metadata.then_some(matched.pattern_id),
                        pattern_text: include_pattern_metadata.then_some(matched.pattern_text),
                        kind: None,
                    })
                })
                .collect::<anyhow::Result<Vec<_>>>()?,
            Some(result.walk_errors),
            0,
        ));
    }

    let mut combined_config = base_config;
    combined_config.json = false;
    combined_config.ndjson = false;
    combined_config.collect_structured_matches = true;
    combined_config.count_only_occurrences =
        combined_config.count && combined_config.only_matching && !combined_config.invert_match;
    combined_config.count = false;
    combined_config.line_number = true;
    combined_config.pattern = patterns.first().cloned().unwrap_or_default();
    combined_config.patterns = patterns.to_vec();
    combined_config.track_binary_match_paths = structured_output;
    combined_config.output_target = NativeOutputTarget::Buffer(Arc::new(Mutex::new(Vec::new())));

    let stats = execute_native_search(combined_config.clone()).map_err(|err| {
        exit_on_native_multi_pattern_ceiling_refusal(err, json_output, &refusal_path)
    })?;
    let full_span_attribution = combined_config.only_matching && !combined_config.invert_match;
    let attribution_matchers = if include_pattern_metadata && !combined_config.invert_match {
        Some(build_pattern_attribution_matchers(
            patterns,
            &combined_config,
        )?)
    } else {
        None
    };

    let mut matches: Vec<SearchMatchJson> = stats
        .matches
        .into_iter()
        .map(|matched| -> anyhow::Result<SearchMatchJson> {
            let (pattern_id, pattern_text, kind) = if matched.is_context {
                (None, None, Some("context"))
            } else {
                let orig_line = matched.pre_replace_raw.as_deref().unwrap_or(&matched.raw);
                let pattern_id =
                    attribution_matchers.as_ref().and_then(|matchers| {
                        matchers.iter().position(|matcher| {
                            if full_span_attribution {
                                if let Some((start, end)) = matched.match_span {
                                    matcher
                                        .find_at(orig_line, start)
                                        .ok()
                                        .flatten()
                                        .is_some_and(|m| m.start() == start && m.end() == end)
                                } else {
                                    matcher.find(orig_line).ok().flatten().is_some_and(|m| {
                                        m.start() == 0 && m.end() == orig_line.len()
                                    })
                                }
                            } else {
                                matcher.is_match(orig_line).unwrap_or(false)
                            }
                        })
                    });
                let pattern_text = pattern_id.map(|id| patterns[id].clone());
                (pattern_id, pattern_text, None)
            };
            let (text, bytes) = native_json_text_fields(&matched.raw);
            let line_number = matched.line_number.ok_or_else(|| {
                anyhow::anyhow!(
                    "native multi-pattern search missing line number for {}",
                    matched.path.display()
                )
            })?;
            let line = usize::try_from(line_number)?;
            Ok(SearchMatchJson {
                file: structured_output_path_str(&matched.path)?,
                line,
                text: text.map(str::to_string),
                bytes,
                raw: matched.raw,
                range: None,
                meta_variables: None,
                pattern_id,
                pattern_text,
                kind,
            })
        })
        .collect::<anyhow::Result<Vec<_>>>()?;

    sort_and_deduplicate_line_matches(&mut matches, full_span_attribution);

    let binary_match_files = if structured_output {
        stats.binary_match_files
    } else {
        0
    };

    Ok((matches, Some(stats.walk_errors), binary_match_files))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn multi_pattern_json_counts_unique_matching_binary_files() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let both = dir.path().join("both.bin");
        let other = dir.path().join("other.bin");
        let text = dir.path().join("text.txt");
        std::fs::write(&both, b"needle other\0payload").expect("binary fixture must be written");
        std::fs::write(&other, b"other\0payload").expect("binary fixture must be written");
        std::fs::write(&text, b"needle in text\n").expect("text fixture must be written");
        let absolute_both = std::fs::canonicalize(&both).expect("binary path must resolve");
        let config = NativeSearchConfig {
            pattern: "needle".to_string(),
            paths: vec![both, absolute_both, other, dir.path().to_path_buf()],
            fixed_strings: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["needle".to_string(), "other".to_string()],
            config,
        )
        .expect("multi-pattern search must complete");

        assert_eq!(matches.len(), 1);
        assert_eq!(binary_match_files, 2);
        assert_eq!(incomplete_paths, Some(0));
    }

    #[test]
    fn fixed_multi_pattern_reports_an_overlapping_line_once() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("overlap.txt");
        std::fs::write(&text, b"alpha beta\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![text],
            fixed_strings: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        )
        .expect("multi-pattern search must complete");

        assert_eq!(
            matches.len(),
            1,
            "one matching line must produce one record"
        );
        assert_eq!(matches[0].pattern_id, Some(0));
        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
    }

    #[test]
    fn fallback_multi_pattern_reports_an_overlapping_line_once() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("overlap.txt");
        std::fs::write(&text, b"ALPHA BETA\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![text],
            fixed_strings: true,
            ignore_case: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        )
        .expect("multi-pattern fallback search must complete");

        assert_eq!(
            matches.len(),
            1,
            "one matching line must produce one record"
        );
        assert_eq!(matches[0].pattern_id, Some(0));
        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
    }

    #[cfg(unix)]
    #[test]
    fn fixed_multi_pattern_propagates_walk_errors() {
        use std::os::unix::fs::PermissionsExt;

        let dir = tempfile::tempdir().expect("fixture directory must be created");
        std::fs::write(dir.path().join("visible.txt"), b"alpha\n")
            .expect("visible fixture must be written");
        let locked = dir.path().join("locked");
        std::fs::create_dir(&locked).expect("locked fixture directory must be created");
        std::fs::write(locked.join("hidden.txt"), b"beta\n")
            .expect("hidden fixture must be written");
        std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o000))
            .expect("locked fixture permissions must be set");

        if std::fs::read_dir(&locked).is_ok() {
            std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o755))
                .expect("locked fixture permissions must be restored");
            eprintln!("SKIP unreadable-dir arm: mode 0o000 did not deny this process");
            return;
        }

        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![dir.path().to_path_buf()],
            fixed_strings: true,
            json: true,
            ..NativeSearchConfig::default()
        };
        let result = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        );
        std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o755))
            .expect("locked fixture permissions must be restored");

        let (matches, incomplete_paths, _) = result.expect("partial search must complete");
        assert_eq!(matches.len(), 1, "readable sibling must still be searched");
        assert!(
            incomplete_paths.is_some_and(|count| count >= 1),
            "unreadable subtree must propagate to the incomplete-path count"
        );
    }

    #[test]
    fn multi_pattern_invert_match_excludes_all_patterns() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("invert.txt");
        std::fs::write(&text, b"alpha\nbeta\nother\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![text],
            invert_match: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        )
        .expect("multi-pattern invert search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].line, 3);
        assert_eq!(matches[0].text.as_deref(), Some("other"));
        assert_eq!(matches[0].pattern_id, None);
        assert_eq!(matches[0].pattern_text, None);
    }

    #[test]
    fn multi_pattern_invert_match_returns_empty_when_all_lines_match() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("all_match.txt");
        std::fs::write(&text, b"alpha\nbeta\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![text],
            invert_match: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        )
        .expect("multi-pattern invert search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert!(matches.is_empty());
    }

    #[test]
    fn multi_pattern_max_count_applies_once_across_patterns_per_file() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let file_a = dir.path().join("a.txt");
        let file_b = dir.path().join("b.txt");
        std::fs::write(&file_a, b"alpha\nbeta\nother\n").expect("fixture a must be written");
        std::fs::write(&file_b, b"alpha\nbeta\nother\n").expect("fixture b must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![file_a, file_b],
            max_count: Some(1),
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        )
        .expect("multi-pattern max-count search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 2);
        for matched in &matches {
            assert_eq!(matched.line, 1);
            assert_eq!(matched.text.as_deref(), Some("alpha"));
            assert_eq!(matched.pattern_id, Some(0));
            assert_eq!(matched.pattern_text.as_deref(), Some("alpha"));
        }
    }

    #[test]
    fn multi_pattern_invert_and_max_count_combined() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("invert_max.txt");
        std::fs::write(&text, b"alpha\nother1\nother2\nbeta\n")
            .expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![text],
            invert_match: true,
            max_count: Some(1),
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        )
        .expect("multi-pattern invert + max-count search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].line, 2);
        assert_eq!(matches[0].text.as_deref(), Some("other1"));
        assert_eq!(matches[0].pattern_id, None);
        assert_eq!(matches[0].pattern_text, None);
    }

    #[test]
    fn multi_pattern_smart_case_respects_uppercase_in_any_pattern() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("smart_case.txt");
        std::fs::write(&text, b"ALPHA\nalpha\nBeta\nbeta\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![text],
            smart_case: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "Beta".to_string()],
            config,
        )
        .expect("multi-pattern smart-case search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 2);
        assert_eq!(matches[0].line, 2);
        assert_eq!(matches[0].text.as_deref(), Some("alpha"));
        assert_eq!(matches[0].pattern_id, Some(0));
        assert_eq!(matches[0].pattern_text.as_deref(), Some("alpha"));
        assert_eq!(matches[1].line, 3);
        assert_eq!(matches[1].text.as_deref(), Some("Beta"));
        assert_eq!(matches[1].pattern_id, Some(1));
        assert_eq!(matches[1].pattern_text.as_deref(), Some("Beta"));
    }

    #[test]
    fn multi_pattern_invert_match_detects_non_matching_binary_file() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let single_line_bin = dir.path().join("single_line.bin");
        let multi_line_bin = dir.path().join("multi_line.bin");
        std::fs::write(&single_line_bin, b"\0alpha\0payload")
            .expect("binary fixture must be written");
        std::fs::write(&multi_line_bin, b"\0alpha\0\nother\n")
            .expect("binary fixture must be written");

        let config_non_matching = NativeSearchConfig {
            pattern: "absent1".to_string(),
            paths: vec![single_line_bin.clone()],
            invert_match: true,
            json: true,
            ..NativeSearchConfig::default()
        };
        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["absent1".to_string(), "absent2".to_string()],
            config_non_matching,
        )
        .expect("multi-pattern invert binary search must complete");
        assert_eq!(incomplete_paths, Some(0));
        assert!(matches.is_empty());
        assert_eq!(binary_match_files, 1);

        let config_only_line_matches = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![single_line_bin],
            invert_match: true,
            json: true,
            ..NativeSearchConfig::default()
        };
        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "absent2".to_string()],
            config_only_line_matches,
        )
        .expect("multi-pattern invert binary search must complete");
        assert_eq!(incomplete_paths, Some(0));
        assert!(matches.is_empty());
        assert_eq!(binary_match_files, 0);

        let config_second_line_non_matching = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![multi_line_bin],
            invert_match: true,
            json: true,
            ..NativeSearchConfig::default()
        };
        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "absent2".to_string()],
            config_second_line_non_matching,
        )
        .expect("multi-pattern invert binary search must complete");
        assert_eq!(incomplete_paths, Some(0));
        assert!(matches.is_empty());
        assert_eq!(binary_match_files, 1);
    }

    #[test]
    fn multi_pattern_replace_preserves_pattern_attribution() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("replace.rs");
        std::fs::write(&text, b"use foo;\nsuper::bar();\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "use".to_string(),
            paths: vec![text],
            replace: Some("X".to_string()),
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) =
            collect_native_multi_pattern_matches(&["use".to_string(), "super".to_string()], config)
                .expect("multi-pattern replace search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 2);
        assert_eq!(matches[0].line, 1);
        assert_eq!(matches[0].text.as_deref(), Some("X foo;"));
        assert_eq!(matches[0].pattern_id, Some(0));
        assert_eq!(matches[0].pattern_text.as_deref(), Some("use"));
        assert_eq!(matches[1].line, 2);
        assert_eq!(matches[1].text.as_deref(), Some("X::bar();"));
        assert_eq!(matches[1].pattern_id, Some(1));
        assert_eq!(matches[1].pattern_text.as_deref(), Some("super"));
    }

    #[test]
    fn multi_pattern_context_without_line_number_flag_preserves_all_distinct_blank_lines() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("blanks.txt");
        std::fs::write(&text, b"alpha\n\nbeta\n\n\ngamma\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "^$".to_string(),
            paths: vec![text],
            line_number: false,
            before_context: 1,
            after_context: 1,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["^$".to_string(), "NotHere22222".to_string()],
            config,
        )
        .expect("multi-pattern context search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        let matched_rows: Vec<&SearchMatchJson> =
            matches.iter().filter(|m| m.kind.is_none()).collect();
        let lines: Vec<usize> = matched_rows.iter().map(|m| m.line).collect();
        assert_eq!(
            matched_rows.len(),
            3,
            "expected 3 distinct blank lines, got lines {lines:?}"
        );
        assert_eq!(lines, vec![2, 4, 5]);
        assert!(matched_rows.iter().all(|m| m.text.as_deref() == Some("")));
        assert!(matched_rows.iter().all(|m| m.pattern_id == Some(0)));
        assert!(matches.iter().any(|m| m.kind == Some("context")));
    }

    #[test]
    fn multi_pattern_context_with_max_count_and_ndjson_without_line_number_flag_keeps_two_matches()
    {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("blanks.txt");
        std::fs::write(&text, b"alpha\n\nbeta\n\n\ngamma\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "^$".to_string(),
            paths: vec![text],
            line_number: false,
            before_context: 1,
            after_context: 1,
            max_count: Some(2),
            ndjson: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["^$".to_string(), "NotHere22222".to_string()],
            config,
        )
        .expect("multi-pattern context ndjson search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        let matched_rows: Vec<&SearchMatchJson> =
            matches.iter().filter(|m| m.kind.is_none()).collect();
        let lines: Vec<usize> = matched_rows.iter().map(|m| m.line).collect();
        assert_eq!(
            matched_rows.len(),
            2,
            "expected 2 distinct blank lines, got lines {lines:?}"
        );
        assert_eq!(lines, vec![2, 4]);
        assert!(matches.iter().any(|m| m.kind == Some("context")));
    }

    #[test]
    fn multi_pattern_only_matching_without_line_number_flag_preserves_distinct_lines() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("only_matching.txt");
        std::fs::write(&text, b"hit\nother\nhit\n").expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "hit".to_string(),
            paths: vec![text],
            line_number: false,
            only_matching: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["hit".to_string(), "absent".to_string()],
            config,
        )
        .expect("multi-pattern only-matching search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        let lines: Vec<usize> = matches.iter().map(|m| m.line).collect();
        assert_eq!(
            matches.len(),
            2,
            "expected 2 distinct matching lines, got lines {lines:?}"
        );
        assert_eq!(lines, vec![1, 3]);
    }

    #[test]
    fn multi_pattern_json_anchored_pattern_counts_matching_binary_file() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let bin = dir.path().join("anchored.bin");
        std::fs::write(&bin, b"\xff\xd8\x00hdr\nGoogle line\n")
            .expect("binary fixture must be written");
        let config = NativeSearchConfig {
            pattern: "^Google".to_string(),
            paths: vec![bin],
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["^Google".to_string(), "NotHere".to_string()],
            config,
        )
        .expect("multi-pattern search must complete");

        assert!(matches.is_empty());
        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 1);
    }

    #[test]
    fn multi_pattern_word_boundary_replace_matches_non_word_leading_patterns() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("tags.html");
        std::fs::write(
            &text,
            b"  <img src=\"a.png\">\n  <p>ok</p>\n  a<img src=\"b.png\">\n  <imgx>\n",
        )
        .expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "<img".to_string(),
            paths: vec![text],
            word_boundary: true,
            replace: Some("X".to_string()),
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) =
            collect_native_multi_pattern_matches(&["<img".to_string(), "<p".to_string()], config)
                .expect("multi-pattern word-boundary replace search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 2);
        assert_eq!(matches[0].line, 1);
        assert_eq!(matches[0].text.as_deref(), Some("  X src=\"a.png\">"));
        assert_eq!(matches[0].pattern_id, Some(0));
        assert_eq!(matches[1].line, 2);
        assert_eq!(matches[1].text.as_deref(), Some("  X>ok</p>"));
        assert_eq!(matches[1].pattern_id, Some(1));
    }

    #[test]
    fn multi_pattern_null_data_strips_nul_terminator_for_replace_and_attribution() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let path = dir.path().join("records.dat");
        std::fs::write(&path, b"header\0Google\0trailer\0").expect("fixture must be written");
        let config = NativeSearchConfig {
            pattern: "^Google$".to_string(),
            paths: vec![path],
            null_data: true,
            replace: Some("X".to_string()),
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["^Google$".to_string(), "^Other$".to_string()],
            config,
        )
        .expect("multi-pattern null-data search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].line, 2);
        assert_eq!(matches[0].text.as_deref(), Some("X"));
        assert_eq!(matches[0].pattern_id, Some(0));
    }

    #[test]
    fn native_search_config_for_command_copies_null_data_and_executes_without_binary_quit() {
        use crate::cli_app::{native_search_config_for_command, CommandCli, Commands};
        use clap::Parser as _;
        use tensor_grep_rs::routing::{BackendSelection, RoutingDecision};

        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let path = dir.path().join("records.dat");
        std::fs::write(&path, b"header\0Google\0trailer\0").expect("fixture must be written");
        let path_str = path.to_string_lossy().to_string();
        let parsed = CommandCli::try_parse_from([
            "tg",
            "search",
            "--cpu",
            "--json",
            "--null-data",
            "--replace",
            "X",
            "^Google$",
            &path_str,
        ])
        .expect("SearchArgs should parse --null-data");
        let Commands::Search(args) = parsed.command else {
            panic!("expected Search command");
        };
        let mut config = native_search_config_for_command(
            &args,
            "^Google$",
            std::slice::from_ref(&path_str),
            false,
            RoutingDecision {
                selection: BackendSelection::NativeCpu,
                reason: "force_cpu",
                allow_rg_fallback: false,
            },
        );
        assert!(
            config.null_data,
            "native_search_config_for_command must preserve null_data"
        );
        let buffer = Arc::new(Mutex::new(Vec::new()));
        config.output_target = NativeOutputTarget::Buffer(Arc::clone(&buffer));

        let stats = tensor_grep_rs::native_search::run_native_search(config)
            .expect("native null-data search must succeed");
        let payload: serde_json::Value =
            serde_json::from_slice(&buffer.lock().expect("buffer lock")).expect("valid json");

        assert_eq!(stats.skipped_binary_files, 0);
        assert_eq!(stats.total_matches, 1);
        assert_eq!(payload["matches"][0]["line"], serde_json::json!(2));
        assert_eq!(payload["matches"][0]["text"], serde_json::json!("X"));
    }

    #[test]
    fn multi_pattern_chunk_parallel_replace_preserves_pattern_attribution() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("chunk_replace.txt");
        let mut contents = String::new();
        for idx in 0..200 {
            if idx % 2 == 0 {
                contents.push_str("alpha line payload\n");
            } else {
                contents.push_str("beta line payload\n");
            }
        }
        std::fs::write(&text, contents.as_bytes()).expect("text fixture must be written");
        let config = NativeSearchConfig {
            pattern: "alpha".to_string(),
            paths: vec![text],
            replace: Some("X".to_string()),
            json: true,
            mmap: true,
            parallel_large_files: true,
            large_file_chunk_threshold_bytes: 128,
            chunk_parallelism_threads: Some(2),
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) = collect_native_multi_pattern_matches(
            &["alpha".to_string(), "beta".to_string()],
            config,
        )
        .expect("chunk-parallel multi-pattern replace search must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 200);
        for (idx, matched) in matches.iter().enumerate() {
            assert_eq!(matched.line, idx + 1);
            assert_eq!(matched.text.as_deref(), Some("X line payload"));
            if idx % 2 == 0 {
                assert_eq!(matched.pattern_id, Some(0));
                assert_eq!(matched.pattern_text.as_deref(), Some("alpha"));
            } else {
                assert_eq!(matched.pattern_id, Some(1));
                assert_eq!(matched.pattern_text.as_deref(), Some("beta"));
            }
        }
    }

    #[test]
    fn multi_pattern_smart_case_ignores_regex_class_escapes_and_preserves_uppercase_literals() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("CONTRIBUTING.md");
        std::fs::write(&text, b"# Contributing to tensor-grep\nfoo\nBAR\nFoo\n")
            .expect("fixture must be written");

        let smart_escape_config = NativeSearchConfig {
            pattern: "^# contribut\\S+".to_string(),
            paths: vec![text.clone()],
            smart_case: true,
            json: true,
            ..NativeSearchConfig::default()
        };
        let (escape_matches, incomplete_paths, binary_match_files) =
            collect_native_multi_pattern_matches(
                &["^# contribut\\S+".to_string(), "qzzz".to_string()],
                smart_escape_config,
            )
            .expect("smart-case multi-pattern regex search must complete");
        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(escape_matches.len(), 1);
        assert_eq!(escape_matches[0].line, 1);
        assert_eq!(
            escape_matches[0].text.as_deref(),
            Some("# Contributing to tensor-grep")
        );
        assert_eq!(escape_matches[0].pattern_id, Some(0));

        let smart_upper_config = NativeSearchConfig {
            pattern: "Foo".to_string(),
            paths: vec![text],
            smart_case: true,
            json: true,
            ..NativeSearchConfig::default()
        };
        let (upper_matches, incomplete_paths, binary_match_files) =
            collect_native_multi_pattern_matches(
                &["Foo".to_string(), "bar".to_string()],
                smart_upper_config,
            )
            .expect("smart-case multi-pattern uppercase search must complete");
        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(upper_matches.len(), 1);
        assert_eq!(upper_matches[0].line, 4);
        assert_eq!(upper_matches[0].text.as_deref(), Some("Foo"));
        assert_eq!(upper_matches[0].pattern_id, Some(0));
    }

    #[test]
    fn multi_pattern_smart_case_aggregates_literals_across_class_only_pattern() {
        let dir = tempfile::tempdir().expect("fixture directory must be created");
        let text = dir.path().join("smart_case_class_only.txt");
        std::fs::write(&text, b"FOO\n123\nbar\n").expect("fixture must be written");
        let config = NativeSearchConfig {
            pattern: "foo".to_string(),
            paths: vec![text],
            smart_case: true,
            json: true,
            ..NativeSearchConfig::default()
        };

        let (matches, incomplete_paths, binary_match_files) =
            collect_native_multi_pattern_matches(&["foo".to_string(), r"\d+".to_string()], config)
                .expect("smart-case multi-pattern search with class-only pattern must complete");

        assert_eq!(incomplete_paths, Some(0));
        assert_eq!(binary_match_files, 0);
        assert_eq!(matches.len(), 2);
        assert_eq!(matches[0].line, 1);
        assert_eq!(matches[0].text.as_deref(), Some("FOO"));
        assert_eq!(matches[0].pattern_id, Some(0));
        assert_eq!(matches[1].line, 2);
        assert_eq!(matches[1].text.as_deref(), Some("123"));
        assert_eq!(matches[1].pattern_id, Some(1));
    }

    #[test]
    fn c17_f04_sort_and_deduplicate_orders_paths_component_wise() {
        let row = |file: &str, line: usize| SearchMatchJson {
            file: file.to_string(),
            line,
            text: Some("hit".to_string()),
            bytes: None,
            raw: Vec::new(),
            range: None,
            meta_variables: None,
            pattern_id: None,
            pattern_text: None,
            kind: None,
        };
        let mut matches = vec![
            row("a-b/c.txt", 1),
            row("a/z.txt", 2),
            row("a/z.txt", 1),
            row("a/z.txt", 1),
        ];
        sort_and_deduplicate_line_matches(&mut matches, false);
        let ordered: Vec<(&str, usize)> =
            matches.iter().map(|m| (m.file.as_str(), m.line)).collect();
        assert_eq!(
            ordered,
            vec![("a/z.txt", 1), ("a/z.txt", 2), ("a-b/c.txt", 1)]
        );
    }
}
