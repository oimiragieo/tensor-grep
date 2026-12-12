use super::{
    execute_native_search, exit_on_native_multi_pattern_ceiling_refusal, native_json_text_fields,
    native_search_config_path_display, NativeSearchConfig, SearchMatchJson,
};
use grep_matcher::Matcher as _;
use grep_regex::{RegexMatcher, RegexMatcherBuilder};
use std::sync::{Arc, Mutex};
use tensor_grep_rs::native_search::{
    effective_ignore_case_many, run_native_fixed_multi_pattern_search_with_stats,
    NativeOutputTarget,
};

fn sort_and_deduplicate_line_matches(matches: &mut Vec<SearchMatchJson>) {
    matches.sort_by(|left, right| {
        left.file
            .cmp(&right.file)
            .then(left.line.cmp(&right.line))
            .then(left.raw.cmp(&right.raw))
            .then(left.pattern_id.cmp(&right.pattern_id))
    });
    matches.dedup_by(|left, right| {
        left.file == right.file && left.line == right.line && left.raw == right.raw
    });
}

fn build_pattern_attribution_matchers(
    patterns: &[String],
    config: &NativeSearchConfig,
) -> anyhow::Result<Vec<RegexMatcher>> {
    let pattern_slices: Vec<&str> = patterns.iter().map(String::as_str).collect();
    let case_insensitive =
        effective_ignore_case_many(&pattern_slices, config.ignore_case, config.smart_case);
    patterns
        .iter()
        .map(|pattern| {
            let mut builder = RegexMatcherBuilder::new();
            builder.case_insensitive(case_insensitive);
            builder.fixed_strings(config.fixed_strings);
            builder.word(config.word_boundary);
            if config.crlf {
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
    let fast_path = run_native_fixed_multi_pattern_search_with_stats(base_config.clone(), patterns)
        .map_err(|err| {
            exit_on_native_multi_pattern_ceiling_refusal(err, json_output, &refusal_path)
        })?;
    if let Some(result) = fast_path {
        return Ok((
            result
                .matches
                .into_iter()
                .map(|matched| {
                    let (text, bytes) = native_json_text_fields(&matched.raw);
                    SearchMatchJson {
                        file: matched.path.to_string_lossy().into_owned(),
                        line: matched.line_number as usize,
                        text: text.map(str::to_string),
                        bytes,
                        raw: matched.raw,
                        range: None,
                        meta_variables: None,
                        pattern_id: include_pattern_metadata.then_some(matched.pattern_id),
                        pattern_text: include_pattern_metadata.then_some(matched.pattern_text),
                    }
                })
                .collect(),
            Some(result.walk_errors),
            0,
        ));
    }

    let mut combined_config = base_config;
    combined_config.json = false;
    combined_config.ndjson = false;
    combined_config.count = false;
    combined_config.pattern = patterns.first().cloned().unwrap_or_default();
    combined_config.patterns = patterns.to_vec();
    combined_config.track_binary_match_paths = structured_output;
    combined_config.output_target = NativeOutputTarget::Buffer(Arc::new(Mutex::new(Vec::new())));

    let stats = execute_native_search(combined_config.clone()).map_err(|err| {
        exit_on_native_multi_pattern_ceiling_refusal(err, json_output, &refusal_path)
    })?;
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
        .map(|matched| {
            let pattern_id = attribution_matchers.as_ref().and_then(|matchers| {
                matchers
                    .iter()
                    .position(|matcher| matcher.is_match(&matched.raw).unwrap_or(false))
            });
            let pattern_text = pattern_id.map(|id| patterns[id].clone());
            let (text, bytes) = native_json_text_fields(&matched.raw);
            SearchMatchJson {
                file: matched.path.to_string_lossy().into_owned(),
                line: matched.line_number.unwrap_or(0) as usize,
                text: text.map(str::to_string),
                bytes,
                raw: matched.raw,
                range: None,
                meta_variables: None,
                pattern_id,
                pattern_text,
            }
        })
        .collect();

    sort_and_deduplicate_line_matches(&mut matches);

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
}
