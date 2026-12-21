use super::*;

#[test]
fn should_emit_with_filename_honors_force_flag_for_single_matching_file() {
    let single_match = vec![SearchMatchJson {
        file: "file1.txt".to_string(),
        line: 1,
        text: Some("alpha".to_string()),
        bytes: None,
        raw: b"alpha".to_vec(),
        range: None,
        meta_variables: None,
        pattern_id: None,
        pattern_text: None,
        kind: None,
    }];
    assert!(!should_emit_with_filename(
        "file1.txt",
        &single_match,
        false
    ));
    assert!(should_emit_with_filename(
        "file1.txt file2.txt",
        &single_match,
        true
    ));
}

#[test]
fn normalize_gpu_sidecar_json_preserves_incomplete_fields_and_omits_when_complete() {
    let incomplete_stdout = serde_json::json!({
        "total_matches": 1,
        "total_files": 1,
        "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
        "routing_gpu_device_ids": [0],
        "result_incomplete": true,
        "incomplete_reason_class": "scan_limit",
        "incomplete_reason": "directory scan exceeded 10 files",
    })
    .to_string();

    let normalized = normalize_gpu_sidecar_json(&incomplete_stdout, &[0], false)
        .expect("incomplete sidecar json must normalize");
    assert_eq!(normalized["result_incomplete"], serde_json::json!(true));
    assert_eq!(
        normalized["incomplete_reason_class"],
        serde_json::json!("scan_limit")
    );
    assert_eq!(
        normalized["incomplete_reason"],
        serde_json::json!("directory scan exceeded 10 files")
    );

    let complete_stdout = serde_json::json!({
        "total_matches": 1,
        "total_files": 1,
        "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
        "routing_gpu_device_ids": [0],
    })
    .to_string();
    let complete = normalize_gpu_sidecar_json(&complete_stdout, &[0], false)
        .expect("complete sidecar json must normalize");
    assert!(complete.get("result_incomplete").is_none());
    assert!(complete.get("incomplete_reason_class").is_none());
    assert!(complete.get("incomplete_reason").is_none());
}

#[test]
fn render_gpu_sidecar_ndjson_lines_emits_incomplete_summary_without_matches_array() {
    let incomplete_stdout = serde_json::json!({
        "total_matches": 1,
        "total_files": 1,
        "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
        "routing_gpu_device_ids": [0],
        "result_incomplete": true,
        "incomplete_reason_class": "scan_limit",
        "incomplete_reason": "directory scan exceeded 10 files",
    })
    .to_string();

    let (lines, is_incomplete) = render_gpu_sidecar_ndjson_lines(
        RoutingDecision::gpu_sidecar(),
        "ERROR",
        ".",
        &[0],
        &incomplete_stdout,
        false,
        true,
    )
    .expect("incomplete sidecar ndjson must render");
    assert!(is_incomplete);
    assert_eq!(lines.len(), 2);

    let match_line: serde_json::Value = serde_json::from_str(&lines[0]).unwrap();
    assert!(match_line.get("matches").is_none());
    assert_eq!(match_line["file"], "a.log");
    assert_eq!(match_line["line"], 3);
    assert_eq!(match_line["text"], "ERROR hit");
    assert_eq!(match_line["routing_gpu_device_ids"], serde_json::json!([0]));

    let summary_line: serde_json::Value = serde_json::from_str(&lines[1]).unwrap();
    assert_eq!(summary_line["type"], "summary");
    assert_eq!(summary_line["total_matches"], 1);
    assert_eq!(summary_line["result_incomplete"], true);
    assert_eq!(summary_line["incomplete_reason_class"], "scan_limit");
    assert_eq!(
        summary_line["incomplete_reason"],
        "directory scan exceeded 10 files"
    );
}

#[test]
fn render_gpu_sidecar_ndjson_lines_zero_match_exit2_emits_routing_and_proof_fields() {
    let zero_match_stdout = serde_json::json!({
        "total_matches": 0,
        "total_files": 0,
        "matches": [],
        "routing_gpu_device_ids": [0],
        "result_incomplete": true,
        "incomplete_reason_class": "scan_limit",
        "incomplete_reason": "directory scan exceeded 10 files",
    })
    .to_string();

    let (lines, is_incomplete) = render_gpu_sidecar_ndjson_lines(
        RoutingDecision::gpu_sidecar(),
        "ERROR",
        ".",
        &[0],
        &zero_match_stdout,
        false,
        true,
    )
    .expect("zero-match incomplete sidecar ndjson must render");
    assert!(is_incomplete);
    assert_eq!(lines.len(), 1);

    let summary_line: serde_json::Value = serde_json::from_str(&lines[0]).unwrap();
    assert_eq!(summary_line["type"], "summary");
    assert_eq!(summary_line["total_matches"], 0);
    assert_eq!(
        summary_line["routing_backend"],
        RoutingDecision::gpu_sidecar().routing_backend()
    );
    assert_eq!(
        summary_line["routing_reason"],
        RoutingDecision::gpu_sidecar().reason
    );
    assert_eq!(summary_line["sidecar_used"], true);
    assert_eq!(
        summary_line["requested_gpu_device_ids"],
        serde_json::json!([0])
    );
    assert_eq!(
        summary_line["routing_gpu_device_ids"],
        serde_json::json!([0])
    );
    assert_eq!(summary_line["gpu_evidence_status"], "unsupported");
    assert_eq!(summary_line["gpu_proof"], false);
    assert_eq!(summary_line["native_gpu_unavailable"], true);
    assert!(summary_line["not_gpu_proof_reason"].is_string());
    assert_eq!(summary_line["result_incomplete"], true);
    assert_eq!(summary_line["incomplete_reason_class"], "scan_limit");
    assert_eq!(
        summary_line["incomplete_reason"],
        "directory scan exceeded 10 files"
    );
}

#[test]
fn gpu_sidecar_output_rejects_out_of_range_routed_device_ids_in_json_and_ndjson() {
    let out_of_range_stdout = serde_json::json!({
        "total_matches": 1,
        "total_files": 1,
        "matches": [{"file": "a.log", "line_number": 3, "text": "ERROR hit"}],
        "routing_gpu_device_ids": [2_147_483_648_u64],
    })
    .to_string();

    assert!(
        render_gpu_sidecar_ndjson_lines(
            RoutingDecision::gpu_sidecar(),
            "ERROR",
            ".",
            &[0],
            &out_of_range_stdout,
            false,
            false,
        )
        .is_err(),
        "ndjson renderer must reject routed GPU device IDs > i32::MAX"
    );
    assert!(
        normalize_gpu_sidecar_json(&out_of_range_stdout, &[0], false).is_err(),
        "json normalizer must reject routed GPU device IDs > i32::MAX"
    );
}

#[test]
fn format_gpu_sidecar_structured_output_maps_three_way_exit_and_propagates_fallback_reason() {
    let patterns = vec!["ERROR".to_string()];
    let make_params = |json: bool, ndjson: bool| GpuSearchParams {
        patterns: &patterns,
        query: "ERROR",
        path: ".",
        line_number: true,
        ignore_case: false,
        smart_case: false,
        fixed_strings: false,
        invert_match: false,
        count: false,
        context: None,
        before_context: None,
        after_context: None,
        max_count: None,
        word_regexp: false,
        globs: Vec::new(),
        hidden: false,
        max_depth: None,
        text: false,
        no_ignore: false,
        gpu_device_ids: &[0],
        json,
        ndjson,
        verbose: false,
        replace: None,
        only_matching: false,
        max_filesize: None,
        color: None,
        no_ignore_vcs: false,
        path_was_implicit: false,
    };

    let no_match_stdout = serde_json::json!({
        "total_matches": 0,
        "total_files": 0,
        "matches": [],
        "routing_gpu_device_ids": [],
        "fallback_reason": "torch_regex_cpu_fallback",
    })
    .to_string();

    for sidecar_exit in [0, 1] {
        let (json_out, json_exit) = format_gpu_sidecar_structured_output(
            &make_params(true, false),
            &no_match_stdout,
            sidecar_exit,
        )
        .expect("zero-match json must format");
        assert_eq!(json_exit, 1);
        let parsed: serde_json::Value = serde_json::from_str(&json_out).unwrap();
        assert_eq!(parsed["total_matches"], 0);
        assert_eq!(parsed["gpu_proof"], false);
        assert_eq!(parsed["fallback_reason"], "torch_regex_cpu_fallback");

        let (ndjson_out, ndjson_exit) = format_gpu_sidecar_structured_output(
            &make_params(false, true),
            &no_match_stdout,
            sidecar_exit,
        )
        .expect("zero-match ndjson must format");
        assert_eq!(ndjson_exit, 1);
        let lines: Vec<&str> = ndjson_out.lines().collect();
        assert_eq!(lines.len(), 1);
        let summary: serde_json::Value = serde_json::from_str(lines[0]).unwrap();
        assert_eq!(summary["type"], "summary");
        assert_eq!(summary["total_matches"], 0);
        assert_eq!(summary["gpu_proof"], false);
        assert_eq!(summary["fallback_reason"], "torch_regex_cpu_fallback");
    }

    let hit_stdout = serde_json::json!({
        "total_matches": 1,
        "total_files": 1,
        "matches": [{"file": "a.log", "line_number": 1, "text": "ERROR hit"}],
        "routing_gpu_device_ids": [],
        "fallback_reason": "torch_regex_cpu_fallback",
    })
    .to_string();
    let (hit_json_out, hit_exit) =
        format_gpu_sidecar_structured_output(&make_params(true, false), &hit_stdout, 0)
            .expect("hit json must format");
    assert_eq!(hit_exit, 0);
    let parsed_hit: serde_json::Value = serde_json::from_str(&hit_json_out).unwrap();
    assert_eq!(parsed_hit["fallback_reason"], "torch_regex_cpu_fallback");
    assert_eq!(parsed_hit["gpu_proof"], false);

    let incomplete_stdout = serde_json::json!({
        "total_matches": 0,
        "total_files": 0,
        "matches": [],
        "routing_gpu_device_ids": [0],
        "result_incomplete": true,
        "incomplete_reason_class": "scan_limit",
        "incomplete_reason": "directory scan exceeded 10 files",
    })
    .to_string();
    let (_, incomplete_exit) =
        format_gpu_sidecar_structured_output(&make_params(true, false), &incomplete_stdout, 2)
            .expect("incomplete json must format");
    assert_eq!(incomplete_exit, 2);

    // Sidecar reports line-based total_matches=5 across 6 -o span entries: NDJSON summary
    // must preserve total_matches=5 rather than recounting span rows.
    let only_matching_stdout = serde_json::json!({
        "total_matches": 5,
        "total_files": 1,
        "matches": [
            {"file": "a.log", "line_number": 1, "text": "ERR"},
            {"file": "a.log", "line_number": 1, "text": "ERR"},
            {"file": "a.log", "line_number": 2, "text": "ERR"},
            {"file": "a.log", "line_number": 3, "text": "ERR"},
            {"file": "a.log", "line_number": 4, "text": "ERR"},
            {"file": "a.log", "line_number": 5, "text": "ERR"},
        ],
        "routing_gpu_device_ids": [0],
    })
    .to_string();
    let (om_ndjson_out, om_ndjson_exit) =
        format_gpu_sidecar_structured_output(&make_params(false, true), &only_matching_stdout, 0)
            .expect("only-matching ndjson must format");
    assert_eq!(om_ndjson_exit, 0);
    let om_lines: Vec<&str> = om_ndjson_out.lines().collect();
    assert_eq!(om_lines.len(), 7);
    let om_summary: serde_json::Value = serde_json::from_str(om_lines[6]).unwrap();
    assert_eq!(om_summary["type"], "summary");
    assert_eq!(om_summary["total_matches"], 5);
}

#[test]
fn c6_21_ndjson_search_lines_include_routed_devices_and_zero_match_summary_routing() {
    let hit_lines = render_ndjson_search_lines(
        RoutingDecision::native_gpu_explicit(),
        "quickstart",
        "README.md",
        &[0],
        &[0],
        vec![SearchMatchJson {
            file: "README.md".to_string(),
            line: 21,
            text: Some("quickstart".to_string()),
            bytes: None,
            raw: b"quickstart".to_vec(),
            range: None,
            meta_variables: None,
            pattern_id: None,
            pattern_text: None,
            kind: None,
        }],
        Some(0),
        (None, None),
        None,
    )
    .expect("hit ndjson must render");
    assert_eq!(hit_lines.len(), 2);
    let hit_match: serde_json::Value = serde_json::from_str(&hit_lines[0]).unwrap();
    assert_eq!(hit_match["routing_gpu_device_ids"], serde_json::json!([0]));
    assert_eq!(hit_match["gpu_proof"], true);
    let hit_summary: serde_json::Value = serde_json::from_str(&hit_lines[1]).unwrap();
    assert_eq!(hit_summary["type"], "summary");
    assert_eq!(
        hit_summary["routing_gpu_device_ids"],
        serde_json::json!([0])
    );
    assert_eq!(hit_summary["gpu_proof"], true);

    let zero_lines = render_ndjson_search_lines(
        RoutingDecision::native_gpu_explicit(),
        "absent",
        "README.md",
        &[0],
        &[0],
        Vec::new(),
        Some(0),
        (None, None),
        None,
    )
    .expect("zero-match ndjson must render");
    assert_eq!(zero_lines.len(), 1);
    let zero_summary: serde_json::Value = serde_json::from_str(&zero_lines[0]).unwrap();
    assert_eq!(zero_summary["type"], "summary");
    assert_eq!(zero_summary["total_matches"], 0);
    assert_eq!(
        zero_summary["routing_backend"],
        RoutingDecision::native_gpu_explicit().routing_backend()
    );
    assert_eq!(
        zero_summary["routing_reason"],
        RoutingDecision::native_gpu_explicit().reason
    );
    assert_eq!(zero_summary["sidecar_used"], false);
    assert_eq!(
        zero_summary["requested_gpu_device_ids"],
        serde_json::json!([0])
    );
    assert_eq!(
        zero_summary["routing_gpu_device_ids"],
        serde_json::json!([0])
    );
    assert_eq!(zero_summary["gpu_proof"], true);
}

#[cfg(all(feature = "cuda", unix))]
#[test]
fn gpu_native_plain_and_count_do_not_merge_colliding_non_utf8_unix_paths() {
    use std::os::unix::ffi::OsStrExt;
    use tensor_grep_rs::gpu_native::{CudaDeviceInfo, GpuNativeSearchMatch};

    let path_a = PathBuf::from(OsStr::from_bytes(b"dir/\xfe.txt"));
    let path_b = PathBuf::from(OsStr::from_bytes(b"dir/\xff.txt"));
    assert_ne!(path_a, path_b);
    assert_eq!(path_a.to_string_lossy(), path_b.to_string_lossy());

    let stats = GpuNativeSearchStats {
        searched_files: 2,
        matched_files: 2,
        total_matches: 2,
        transfer_bytes: 16,
        pattern_count: 1,
        selected_device: CudaDeviceInfo {
            device_id: 0,
            name: "test".to_string(),
            compute_capability: (8, 0),
        },
        selected_devices: Vec::new(),
        device_stats: Vec::new(),
        matches: vec![
            GpuNativeSearchMatch {
                path: path_a,
                line_number: 1,
                raw: b"needle".to_vec(),
                pattern_id: 0,
                pattern_text: "needle".to_string(),
            },
            GpuNativeSearchMatch {
                path: path_b,
                line_number: 1,
                raw: b"needle".to_vec(),
                pattern_id: 0,
                pattern_text: "needle".to_string(),
            },
        ],
        pipeline: GpuPipelineStats::default(),
        walk_errors: 0,
    };

    let mut plain_buf = Vec::new();
    write_gpu_native_plain_results("nonexistent-single-path", &stats, true, &mut plain_buf)
        .expect("plain output must succeed");
    let plain_out = String::from_utf8(plain_buf).expect("display output must be valid UTF-8");
    let plain_lines: Vec<&str> = plain_out.lines().collect();
    assert_eq!(plain_lines.len(), 2);
    assert_eq!(plain_lines[0], "dir/\u{FFFD}.txt:1:needle");
    assert_eq!(plain_lines[1], "dir/\u{FFFD}.txt:1:needle");

    let mut count_buf = Vec::new();
    write_gpu_native_count_results("nonexistent-single-path", &stats, &mut count_buf)
        .expect("count output must succeed");
    let count_out = String::from_utf8(count_buf).expect("display output must be valid UTF-8");
    let count_lines: Vec<&str> = count_out.lines().collect();
    assert_eq!(count_lines.len(), 2);
    assert_eq!(count_lines[0], "dir/\u{FFFD}.txt:1");
    assert_eq!(count_lines[1], "dir/\u{FFFD}.txt:1");
}
