use std::fs;
use std::io::Write;
use std::process::Command;

use serde_json::Value;
use tempfile::tempdir;
use tensor_grep_rs::backend_ast::MAX_REWRITE_FILE_BYTES;

fn run_tg(args: &[&str], current_dir: &std::path::Path) -> std::process::Output {
    Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(current_dir)
        .args(args)
        .env("TG_DISABLE_RG", "1")
        .env_remove("TG_SIDECAR_SCRIPT")
        .env_remove("TG_SIDECAR_PYTHON")
        .env("TG_TEST_CUDA_BEHAVIOR", "no-devices")
        .output()
        .expect("tg binary must execute")
}

#[test]
fn c6_06_multi_pattern_only_matching_preserves_spans_order_duplicates_and_line_totals() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("sample.txt");
    fs::write(
        &file,
        "header\nRun 30-second quickstart and 30-second again\ntail\n",
    )
    .unwrap();
    let file_str = file.to_str().unwrap();

    // JSON
    let json_out = run_tg(
        &[
            "search",
            "--cpu",
            "--json",
            "-o",
            "-e",
            "30-second",
            "-e",
            "quickstart",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(
        json_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&json_out.stdout),
        String::from_utf8_lossy(&json_out.stderr)
    );
    let payload: Value = serde_json::from_slice(&json_out.stdout).expect("valid json");
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(
        payload["match_counts_by_file"][file_str], 1,
        "payload={payload}"
    );
    let matches = payload["matches"].as_array().unwrap();
    let texts: Vec<&str> = matches
        .iter()
        .map(|m| m["text"].as_str().unwrap())
        .collect();
    let pids: Vec<u64> = matches
        .iter()
        .map(|m| m["pattern_id"].as_u64().unwrap())
        .collect();
    let ptexts: Vec<&str> = matches
        .iter()
        .map(|m| m["pattern_text"].as_str().unwrap())
        .collect();
    assert_eq!(texts, vec!["30-second", "quickstart", "30-second"]);
    assert_eq!(pids, vec![0, 1, 0]);
    assert_eq!(ptexts, vec!["30-second", "quickstart", "30-second"]);
    assert!(matches.iter().all(|m| m["line"] == 2));

    // NDJSON
    let ndjson_out = run_tg(
        &[
            "search",
            "--cpu",
            "--ndjson",
            "-o",
            "-e",
            "30-second",
            "-e",
            "quickstart",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(ndjson_out.status.code(), Some(0));
    let records: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(records.len(), 4, "records={records:?}");
    assert_eq!(records[0]["text"], "30-second");
    assert_eq!(records[1]["text"], "quickstart");
    assert_eq!(records[2]["text"], "30-second");
    assert_eq!(records[3]["type"], "summary");
    assert_eq!(records[3]["total_matches"], 1);
}

#[test]
fn c6_06_multi_pattern_only_matching_replace_preserves_per_span_pattern_attribution() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("replace.txt");
    fs::write(&file, "alpha beta\n").unwrap();
    let file_str = file.to_str().unwrap();

    for format in ["--json", "--ndjson"] {
        let out = run_tg(
            &[
                "search", "--cpu", format, "-o", "-r", "R", "-e", "alpha", "-e", "beta", file_str,
            ],
            dir.path(),
        );
        assert_eq!(
            out.status.code(),
            Some(0),
            "format={format} stdout={}\nstderr={}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        if format == "--json" {
            let payload: Value = serde_json::from_slice(&out.stdout).unwrap();
            assert_eq!(payload["total_matches"], 1, "payload={payload}");
            let matches = payload["matches"].as_array().unwrap();
            assert_eq!(matches.len(), 2, "payload={payload}");
            assert_eq!(matches[0]["text"], "R");
            assert_eq!(matches[0]["pattern_id"], 0);
            assert_eq!(matches[0]["pattern_text"], "alpha");
            assert_eq!(matches[1]["text"], "R");
            assert_eq!(matches[1]["pattern_id"], 1);
            assert_eq!(matches[1]["pattern_text"], "beta");
        } else {
            let records: Vec<Value> = String::from_utf8_lossy(&out.stdout)
                .lines()
                .map(|line| serde_json::from_str(line).expect("valid ndjson"))
                .collect();
            assert_eq!(records.len(), 3, "records={records:?}");
            assert_eq!(records[0]["text"], "R");
            assert_eq!(records[0]["pattern_id"], 0);
            assert_eq!(records[0]["pattern_text"], "alpha");
            assert_eq!(records[1]["text"], "R");
            assert_eq!(records[1]["pattern_id"], 1);
            assert_eq!(records[1]["pattern_text"], "beta");
            assert_eq!(records[2]["type"], "summary");
            assert_eq!(records[2]["total_matches"], 1);
        }
    }
}

#[test]
fn c6_06_multi_pattern_context_emits_kind_context_without_inflating_counts() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("ctx.txt");
    fs::write(
        &file,
        "header\nRun 30-second quickstart\nafter1\nafter2\ntail\n",
    )
    .unwrap();
    let file_str = file.to_str().unwrap();

    // JSON with -A 2
    let json_out = run_tg(
        &[
            "search",
            "--cpu",
            "--json",
            "-A",
            "2",
            "-e",
            "30-second",
            "-e",
            "quickstart",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(json_out.status.code(), Some(0));
    let payload: Value = serde_json::from_slice(&json_out.stdout).unwrap();
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(payload["total_files"], 1, "payload={payload}");
    assert_eq!(
        payload["match_counts_by_file"][file_str], 1,
        "payload={payload}"
    );
    let matches = payload["matches"].as_array().unwrap();
    assert_eq!(matches.len(), 3, "payload={payload}");
    assert_eq!(matches[0]["line"], 2);
    assert!(matches[0].get("kind").is_none());
    assert_eq!(matches[0]["pattern_id"], 0);
    assert_eq!(matches[1]["line"], 3);
    assert_eq!(matches[1]["text"], "after1");
    assert_eq!(matches[1]["kind"], "context");
    assert!(matches[1].get("pattern_id").is_none());
    assert_eq!(matches[2]["line"], 4);
    assert_eq!(matches[2]["text"], "after2");
    assert_eq!(matches[2]["kind"], "context");
    assert!(matches[2].get("pattern_id").is_none());

    // NDJSON with -B 1 -A 1
    let ndjson_out = run_tg(
        &[
            "search",
            "--cpu",
            "--ndjson",
            "-B",
            "1",
            "-A",
            "1",
            "-e",
            "30-second",
            "-e",
            "quickstart",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(ndjson_out.status.code(), Some(0));
    let records: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(records.len(), 4, "records={records:?}");
    assert_eq!(records[0]["line"], 1);
    assert_eq!(records[0]["text"], "header");
    assert_eq!(records[0]["kind"], "context");
    assert_eq!(records[1]["line"], 2);
    assert!(records[1].get("kind").is_none());
    assert_eq!(records[2]["line"], 3);
    assert_eq!(records[2]["text"], "after1");
    assert_eq!(records[2]["kind"], "context");
    assert_eq!(records[3]["type"], "summary");
    assert_eq!(records[3]["total_matches"], 1);

    // Negative control: no matches exits 1 with 0 total_matches
    let miss_out = run_tg(
        &[
            "search",
            "--cpu",
            "--json",
            "-B",
            "1",
            "-e",
            "missing_one",
            "-e",
            "missing_two",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(miss_out.status.code(), Some(1));
    let miss_payload: Value = serde_json::from_slice(&miss_out.stdout).unwrap();
    assert_eq!(miss_payload["total_matches"], 0);
    assert_eq!(miss_payload["matches"].as_array().unwrap().len(), 0);
}

#[test]
fn c6_12_overlapping_dir_and_file_operands_are_not_double_counted() {
    let dir = tempdir().unwrap();
    let docs = dir.path().join("docs");
    fs::create_dir(&docs).unwrap();
    let arch = docs.join("architecture.md");
    let other = docs.join("other.md");
    fs::write(&arch, "Repository walks use ignore crate\n").unwrap();
    fs::write(&other, "Nothing interesting here\n").unwrap();

    // Single-pattern JSON + NDJSON with overlapping relative dir and file operands
    for format in ["--json", "--ndjson"] {
        let out = run_tg(
            &[
                "search",
                "--cpu",
                format,
                "-m",
                "1",
                "-F",
                "Repository walks use",
                "docs",
                "docs/architecture.md",
            ],
            dir.path(),
        );
        assert_eq!(
            out.status.code(),
            Some(0),
            "format={format} stdout={}\nstderr={}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        if format == "--json" {
            let payload: Value = serde_json::from_slice(&out.stdout).unwrap();
            assert_eq!(payload["total_matches"], 1, "payload={payload}");
            assert_eq!(payload["total_files"], 1, "payload={payload}");
            assert_eq!(
                payload["matches"].as_array().unwrap().len(),
                1,
                "payload={payload}"
            );
        } else {
            let records: Vec<Value> = String::from_utf8_lossy(&out.stdout)
                .lines()
                .map(|line| serde_json::from_str(line).expect("valid ndjson"))
                .collect();
            assert_eq!(records.len(), 1, "records={records:?}");
            assert_eq!(records[0]["line"], 1);
            assert_eq!(records[0]["text"], "Repository walks use ignore crate");
        }
    }

    // Multi-pattern fixed fast-path with overlapping operands
    let mp_out = run_tg(
        &[
            "search",
            "--cpu",
            "--json",
            "-F",
            "-e",
            "Repository walks use",
            "-e",
            "absent_pattern",
            "./docs",
            "docs/architecture.md",
        ],
        dir.path(),
    );
    assert_eq!(mp_out.status.code(), Some(0));
    let mp_payload: Value = serde_json::from_slice(&mp_out.stdout).unwrap();
    assert_eq!(mp_payload["total_matches"], 1, "payload={mp_payload}");
    assert_eq!(mp_payload["total_files"], 1, "payload={mp_payload}");
    assert_eq!(mp_payload["matches"].as_array().unwrap().len(), 1);

    // Positive control: two distinct matching files yield 2, not 3
    fs::write(&other, "Repository walks use another path\n").unwrap();
    let two_out = run_tg(
        &[
            "search",
            "--cpu",
            "--json",
            "-m",
            "1",
            "-F",
            "Repository walks use",
            "docs",
            "docs/architecture.md",
        ],
        dir.path(),
    );
    assert_eq!(two_out.status.code(), Some(0));
    let two_payload: Value = serde_json::from_slice(&two_out.stdout).unwrap();
    assert_eq!(two_payload["total_matches"], 2, "payload={two_payload}");
    assert_eq!(two_payload["total_files"], 2, "payload={two_payload}");
    assert_eq!(two_payload["matches"].as_array().unwrap().len(), 2);
}

#[test]
fn c6_13_ast_search_discloses_oversized_file_and_exits_two() {
    let dir = tempdir().unwrap();
    let big = dir.path().join("big.py");
    {
        let mut f = fs::File::create(&big).unwrap();
        f.write_all(b"print(123)\n").unwrap();
        f.set_len(MAX_REWRITE_FILE_BYTES + 1).unwrap();
    }
    let big_str = big.to_str().unwrap();

    // JSON single oversized file -> exit 2, scan_limit disclosure, stderr warning
    let json_out = run_tg(
        &[
            "run",
            "--lang",
            "python",
            "-p",
            "print(123)",
            "--json",
            big_str,
        ],
        dir.path(),
    );
    assert_eq!(
        json_out.status.code(),
        Some(2),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&json_out.stdout),
        String::from_utf8_lossy(&json_out.stderr)
    );
    let payload: Value = serde_json::from_slice(&json_out.stdout).unwrap();
    assert_eq!(payload["result_incomplete"], true, "payload={payload}");
    assert_eq!(
        payload["incomplete_reason_class"], "scan_limit",
        "payload={payload}"
    );
    assert_eq!(payload["incomplete_paths_count"], 1, "payload={payload}");
    let stderr = String::from_utf8_lossy(&json_out.stderr);
    assert!(stderr.contains("100 MiB"), "stderr={stderr}");

    // Plain single oversized file -> exit 2, stderr warning
    let plain_out = run_tg(
        &["run", "--lang", "python", "-p", "print(123)", big_str],
        dir.path(),
    );
    assert_eq!(plain_out.status.code(), Some(2));
    let plain_stderr = String::from_utf8_lossy(&plain_out.stderr);
    assert!(plain_stderr.contains("100 MiB"), "stderr={plain_stderr}");

    // Directory with one normal match + one oversized file -> emits match AND exits 2
    let small = dir.path().join("small.py");
    fs::write(&small, "print(123)\n").unwrap();
    let dir_json = run_tg(
        &[
            "run",
            "--lang",
            "python",
            "-p",
            "print(123)",
            "--json",
            dir.path().to_str().unwrap(),
        ],
        dir.path(),
    );
    assert_eq!(dir_json.status.code(), Some(2));
    let dir_payload: Value = serde_json::from_slice(&dir_json.stdout).unwrap();
    assert_eq!(dir_payload["total_matches"], 1, "payload={dir_payload}");
    assert_eq!(dir_payload["result_incomplete"], true);
    assert_eq!(dir_payload["incomplete_reason_class"], "scan_limit");
    assert_eq!(dir_payload["incomplete_paths_count"], 1);

    let dir_plain = run_tg(
        &[
            "run",
            "--lang",
            "python",
            "-p",
            "print(123)",
            dir.path().to_str().unwrap(),
        ],
        dir.path(),
    );
    assert_eq!(dir_plain.status.code(), Some(2));
    let dir_stdout = String::from_utf8_lossy(&dir_plain.stdout);
    assert!(dir_stdout.contains("print(123)"), "stdout={dir_stdout}");

    // Negative control: empty file exits 1 with no result_incomplete
    let empty = dir.path().join("empty.py");
    fs::write(&empty, b"").unwrap();
    let empty_out = run_tg(
        &[
            "run",
            "--lang",
            "python",
            "-p",
            "print(123)",
            "--json",
            empty.to_str().unwrap(),
        ],
        dir.path(),
    );
    assert_eq!(empty_out.status.code(), Some(1));
    let empty_payload: Value = serde_json::from_slice(&empty_out.stdout).unwrap();
    assert_eq!(empty_payload["total_matches"], 0);
    assert!(empty_payload.get("result_incomplete").is_none());
}

#[test]
fn c6_18_explicit_gpu_fallback_preserves_directional_context() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("ctx.txt");
    fs::write(&file, "before1\nbefore2\nneedle\nafter1\nafter2\n").unwrap();
    let file_str = file.to_str().unwrap();

    // -A 2 -> only lines 3, 4, 5 (never lines 1, 2)
    let after_out = run_tg(
        &[
            "search",
            "--gpu-device-ids",
            "0",
            "--json",
            "-A",
            "2",
            "needle",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(
        after_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&after_out.stdout),
        String::from_utf8_lossy(&after_out.stderr)
    );
    let after_payload: Value = serde_json::from_slice(&after_out.stdout).unwrap();
    let after_lines: Vec<u64> = after_payload["matches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["line"].as_u64().unwrap())
        .collect();
    assert_eq!(after_lines, vec![3, 4, 5], "payload={after_payload}");

    // -B 1 -> only lines 2, 3
    let before_out = run_tg(
        &[
            "search",
            "--gpu-device-ids",
            "0",
            "--json",
            "-B",
            "1",
            "needle",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(before_out.status.code(), Some(0));
    let before_payload: Value = serde_json::from_slice(&before_out.stdout).unwrap();
    let before_lines: Vec<u64> = before_payload["matches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["line"].as_u64().unwrap())
        .collect();
    assert_eq!(before_lines, vec![2, 3], "payload={before_payload}");

    // -C 2 -B 1 -> 1 before, 2 after -> lines 2, 3, 4, 5
    let override_out = run_tg(
        &[
            "search",
            "--gpu-device-ids",
            "0",
            "--json",
            "-C",
            "2",
            "-B",
            "1",
            "needle",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(override_out.status.code(), Some(0));
    let override_payload: Value = serde_json::from_slice(&override_out.stdout).unwrap();
    let override_lines: Vec<u64> = override_payload["matches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["line"].as_u64().unwrap())
        .collect();
    assert_eq!(
        override_lines,
        vec![2, 3, 4, 5],
        "payload={override_payload}"
    );
}

#[test]
fn c6_13_load_search_source_status_distinguishes_loaded_empty_and_oversized() {
    use tensor_grep_rs::backend_ast::{
        load_search_source_status_with_limit, AstBackend, AstSourceLoad,
    };

    let dir = tempdir().unwrap();
    let small = dir.path().join("ok.py");
    let empty = dir.path().join("empty.py");
    let binary = dir.path().join("bin.py");
    fs::write(&small, "print(123)\n").unwrap();
    fs::write(&empty, b"").unwrap();
    fs::write(&binary, b"print(1)\0").unwrap();

    assert_eq!(
        load_search_source_status_with_limit(&small, 1024).unwrap(),
        AstSourceLoad::Loaded("print(123)\n".to_string())
    );
    assert_eq!(
        load_search_source_status_with_limit(&small, 4).unwrap(),
        AstSourceLoad::Oversized
    );
    assert_eq!(
        load_search_source_status_with_limit(&empty, 1024).unwrap(),
        AstSourceLoad::SkippedEmptyOrBinary
    );
    assert_eq!(
        load_search_source_status_with_limit(&binary, 1024).unwrap(),
        AstSourceLoad::SkippedEmptyOrBinary
    );

    let big = dir.path().join("big.py");
    {
        let mut f = fs::File::create(&big).unwrap();
        f.write_all(b"print(123)\n").unwrap();
        f.set_len(MAX_REWRITE_FILE_BYTES + 1).unwrap();
    }
    let backend = AstBackend::new();
    let stats = backend
        .search_with_stats("print(123)", "python", dir.path().to_str().unwrap())
        .unwrap();
    assert_eq!(stats.matches.len(), 1);
    assert_eq!(stats.oversized_files, 1);

    let cli_stats = backend
        .search_for_cli_with_stats("print(123)", "python", dir.path().to_str().unwrap())
        .unwrap();
    assert_eq!(cli_stats.matches.len(), 1);
    assert_eq!(cli_stats.oversized_files, 1);

    let many_stats = backend
        .search_many_for_cli_with_stats("print(123)", "python", &[small, big])
        .unwrap();
    assert_eq!(many_stats.matches.len(), 1);
    assert_eq!(many_stats.oversized_files, 1);
}

#[test]
fn c6_06_multi_pattern_only_matching_overlapping_patterns_attribute_full_span() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("overlap.txt");
    fs::write(&file, "ab\nb ab\n").unwrap();
    let file_str = file.to_str().unwrap();

    for replace_arg in [None, Some("X")] {
        let mut json_args = vec!["search", "--cpu", "--json", "-o"];
        if let Some(rep) = replace_arg {
            json_args.extend(["-r", rep]);
        }
        json_args.extend(["-e", "b", "-e", "ab", file_str]);

        let json_out = run_tg(&json_args, dir.path());
        assert_eq!(
            json_out.status.code(),
            Some(0),
            "stdout={}\nstderr={}",
            String::from_utf8_lossy(&json_out.stdout),
            String::from_utf8_lossy(&json_out.stderr)
        );
        let payload: Value = serde_json::from_slice(&json_out.stdout).expect("valid json");
        assert_eq!(payload["total_matches"], 2, "payload={payload}");
        let matches = payload["matches"].as_array().unwrap();
        assert_eq!(matches.len(), 3, "payload={payload}");
        assert_eq!(matches[0]["line"], 1);
        assert_eq!(matches[0]["text"], replace_arg.unwrap_or("ab"));
        assert_eq!(matches[0]["pattern_id"], 1);
        assert_eq!(matches[0]["pattern_text"], "ab");
        assert_eq!(matches[1]["line"], 2);
        assert_eq!(matches[1]["text"], replace_arg.unwrap_or("b"));
        assert_eq!(matches[1]["pattern_id"], 0);
        assert_eq!(matches[1]["pattern_text"], "b");
        assert_eq!(matches[2]["line"], 2);
        assert_eq!(matches[2]["text"], replace_arg.unwrap_or("ab"));
        assert_eq!(matches[2]["pattern_id"], 1);
        assert_eq!(matches[2]["pattern_text"], "ab");

        let mut ndjson_args = vec!["search", "--cpu", "--ndjson", "-o"];
        if let Some(rep) = replace_arg {
            ndjson_args.extend(["-r", rep]);
        }
        ndjson_args.extend(["-e", "b", "-e", "ab", file_str]);

        let ndjson_out = run_tg(&ndjson_args, dir.path());
        assert_eq!(ndjson_out.status.code(), Some(0));
        let records: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
            .lines()
            .map(|line| serde_json::from_str(line).expect("valid ndjson"))
            .collect();
        assert_eq!(records.len(), 4, "records={records:?}");
        assert_eq!(records[0]["pattern_id"], 1);
        assert_eq!(records[0]["pattern_text"], "ab");
        assert_eq!(records[1]["pattern_id"], 0);
        assert_eq!(records[1]["pattern_text"], "b");
        assert_eq!(records[2]["pattern_id"], 1);
        assert_eq!(records[2]["pattern_text"], "ab");
        assert_eq!(records[3]["type"], "summary");
        assert_eq!(records[3]["total_matches"], 2);
    }
}

#[test]
fn c6_06_multi_pattern_only_matching_preserves_original_line_boundaries_for_anchors() {
    let dir = tempdir().unwrap();

    // Start anchor `^foo` vs `foo` on `xfoo` (and positive control `foo xfoo`)
    let start_file = dir.path().join("start_anchor.txt");
    fs::write(&start_file, "xfoo\nfoo xfoo\n").unwrap();
    let start_str = start_file.to_str().unwrap();

    for replace_arg in [None, Some("R")] {
        let mut args = vec!["search", "--cpu", "--json", "-o"];
        if let Some(rep) = replace_arg {
            args.extend(["-r", rep]);
        }
        args.extend(["-e", "^foo", "-e", "foo", start_str]);

        let out = run_tg(&args, dir.path());
        assert_eq!(
            out.status.code(),
            Some(0),
            "stdout={}\nstderr={}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        let payload: Value = serde_json::from_slice(&out.stdout).expect("valid json");
        assert_eq!(payload["total_matches"], 2, "payload={payload}");
        let matches = payload["matches"].as_array().unwrap();
        assert_eq!(matches.len(), 3, "payload={payload}");
        // Line 1: "xfoo" -> ^foo did not match at offset 1, must attribute to pattern 1 ("foo")
        assert_eq!(matches[0]["line"], 1);
        assert_eq!(matches[0]["text"], replace_arg.unwrap_or("foo"));
        assert_eq!(matches[0]["pattern_id"], 1);
        assert_eq!(matches[0]["pattern_text"], "foo");
        // Line 2: "foo xfoo" -> first span at offset 0 matches "^foo", second at offset 5 matches "foo"
        assert_eq!(matches[1]["line"], 2);
        assert_eq!(matches[1]["text"], replace_arg.unwrap_or("foo"));
        assert_eq!(matches[1]["pattern_id"], 0);
        assert_eq!(matches[1]["pattern_text"], "^foo");
        assert_eq!(matches[2]["line"], 2);
        assert_eq!(matches[2]["text"], replace_arg.unwrap_or("foo"));
        assert_eq!(matches[2]["pattern_id"], 1);
        assert_eq!(matches[2]["pattern_text"], "foo");
    }

    // End anchor `foo$` vs `foo` on `foox` (and positive control `foox foo`)
    let end_file = dir.path().join("end_anchor.txt");
    fs::write(&end_file, "foox\nfoox foo\n").unwrap();
    let end_str = end_file.to_str().unwrap();

    let end_out = run_tg(
        &[
            "search", "--cpu", "--json", "-o", "-e", "foo$", "-e", "foo", end_str,
        ],
        dir.path(),
    );
    assert_eq!(
        end_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&end_out.stdout),
        String::from_utf8_lossy(&end_out.stderr)
    );
    let end_payload: Value = serde_json::from_slice(&end_out.stdout).expect("valid json");
    assert_eq!(end_payload["total_matches"], 2, "payload={end_payload}");
    let end_matches = end_payload["matches"].as_array().unwrap();
    assert_eq!(end_matches.len(), 3, "payload={end_payload}");
    // Line 1: "foox" -> foo$ did not match, must attribute to pattern 1 ("foo")
    assert_eq!(end_matches[0]["line"], 1);
    assert_eq!(end_matches[0]["text"], "foo");
    assert_eq!(end_matches[0]["pattern_id"], 1);
    assert_eq!(end_matches[0]["pattern_text"], "foo");
    // Line 2: "foox foo" -> first span attributes to "foo" (1), second span attributes to "foo$" (0)
    assert_eq!(end_matches[1]["line"], 2);
    assert_eq!(end_matches[1]["text"], "foo");
    assert_eq!(end_matches[1]["pattern_id"], 1);
    assert_eq!(end_matches[1]["pattern_text"], "foo");
    assert_eq!(end_matches[2]["line"], 2);
    assert_eq!(end_matches[2]["text"], "foo");
    assert_eq!(end_matches[2]["pattern_id"], 0);
    assert_eq!(end_matches[2]["pattern_text"], "foo$");
}

#[test]
fn c6_13_ast_scan_discloses_oversized_file_and_exits_two() {
    let dir = tempdir().unwrap();
    fs::create_dir_all(dir.path().join("rules")).unwrap();
    fs::write(
        dir.path().join("sgconfig.yml"),
        "ruleDirs: [rules]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        dir.path().join("rules").join("r1.yml"),
        "id: r1\nlanguage: python\nrule:\n  pattern: 'print(123)'\n",
    )
    .unwrap();
    let small = dir.path().join("small.py");
    fs::write(&small, "print(123)\n").unwrap();
    let big = dir.path().join("big.py");
    {
        let mut f = fs::File::create(&big).unwrap();
        f.write_all(b"print(123)\n").unwrap();
        f.set_len(MAX_REWRITE_FILE_BYTES + 1).unwrap();
    }

    let scan_out = run_tg(&["scan"], dir.path());
    assert_eq!(
        scan_out.status.code(),
        Some(2),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&scan_out.stdout),
        String::from_utf8_lossy(&scan_out.stderr)
    );
    let stdout = String::from_utf8_lossy(&scan_out.stdout);
    let stderr = String::from_utf8_lossy(&scan_out.stderr);
    assert!(
        stdout.contains("[scan] rule=r1 lang=python matches=1 files=1"),
        "stdout={stdout}"
    );
    assert!(
        stderr.contains("tg: skipped 1 AST source file(s) exceeding 100 MiB size limit: ")
            && stderr.contains("big.py"),
        "stderr={stderr}"
    );

    // The same scan through the resident worker.
    let mut worker = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args(["worker", "--port", "0"])
        .spawn()
        .unwrap();
    let port_file = dir.path().join(".tg_cache/ast/worker_port.txt");
    for _ in 0..200 {
        if port_file.exists() {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    let resident = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .env("TG_RESIDENT_AST", "1")
        .arg("scan")
        .output();
    let served = port_file.exists();
    worker.kill().unwrap();
    worker.wait().unwrap();
    assert!(served, "the worker did not start");
    assert_eq!(resident.unwrap().status.code(), Some(2));

    // Negative control: removing the oversized file emits no 100 MiB warning and exits 0
    fs::remove_file(&big).unwrap();
    let clean_out = run_tg(&["scan"], dir.path());
    assert_eq!(
        clean_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&clean_out.stdout),
        String::from_utf8_lossy(&clean_out.stderr)
    );
    let clean_stderr = String::from_utf8_lossy(&clean_out.stderr);
    assert!(!clean_stderr.contains("100 MiB"), "stderr={clean_stderr}");
}

#[test]
fn c6_13_ast_scan_deduplicates_oversized_file_across_native_and_wrapper_rules() {
    let dir = tempdir().unwrap();
    fs::create_dir_all(dir.path().join("rules")).unwrap();
    fs::write(
        dir.path().join("sgconfig.yml"),
        "ruleDirs: [rules]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        dir.path().join("rules").join("r_native.yml"),
        "id: r-native\nlanguage: python\nrule:\n  pattern: 'alpha'\n",
    )
    .unwrap();
    fs::write(
        dir.path().join("rules").join("r_wrapper.yml"),
        "id: r-wrapper\nlanguage: python\nrule:\n  pattern: 'print(123)'\n",
    )
    .unwrap();
    fs::write(dir.path().join("small.py"), "alpha = 1\nprint(123)\n").unwrap();
    let big = dir.path().join("big.py");
    {
        let mut f = fs::File::create(&big).unwrap();
        f.write_all(b"alpha = 2\nprint(123)\n").unwrap();
        f.set_len(MAX_REWRITE_FILE_BYTES + 1).unwrap();
    }

    let scan_out = run_tg(&["scan"], dir.path());
    assert_eq!(
        scan_out.status.code(),
        Some(2),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&scan_out.stdout),
        String::from_utf8_lossy(&scan_out.stderr)
    );
    let stdout = String::from_utf8_lossy(&scan_out.stdout);
    let stderr = String::from_utf8_lossy(&scan_out.stderr);
    assert!(
        stdout.contains("Scan completed. rules=2 matched_rules=2 total_matches=2"),
        "stdout={stdout}"
    );
    assert!(
        stderr.contains("tg: skipped 1 AST source file(s) exceeding 100 MiB size limit: ")
            && stderr.contains("big.py"),
        "stderr={stderr}"
    );
}
