use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::{Arc, Mutex};

use serde_json::Value;
use tempfile::tempdir;
use tensor_grep_rs::native_search::{run_native_search, NativeOutputTarget, NativeSearchConfig};

fn buffer_target() -> (NativeOutputTarget, Arc<Mutex<Vec<u8>>>) {
    let buffer = Arc::new(Mutex::new(Vec::new()));
    (NativeOutputTarget::Buffer(Arc::clone(&buffer)), buffer)
}

fn read_buffer(buffer: &Arc<Mutex<Vec<u8>>>) -> String {
    String::from_utf8(buffer.lock().expect("buffer lock").clone()).expect("UTF-8 test output")
}

fn run_tg(dir: &Path, args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir)
        .args(args)
        .output()
        .expect("tg binary must execute")
}

#[test]
fn c7_08_overlapping_directory_roots_deduplicate_parallel_collection_and_streaming() {
    let dir = tempdir().unwrap();
    let parent = dir.path().join("parent");
    let child = parent.join("child");
    fs::create_dir_all(&child).unwrap();
    fs::write(child.join("a.txt"), "UNIQUE line\n").unwrap();

    let aliased_child = parent.join(".").join("child");
    let root_pairs = [
        vec![parent.clone(), child.clone()],
        vec![parent.clone(), aliased_child],
    ];

    for roots in &root_pairs {
        // 1. Native parallel JSON path (max_count: None)
        let (target, buffer) = buffer_target();
        let stats = run_native_search(NativeSearchConfig {
            pattern: "UNIQUE".to_string(),
            paths: roots.clone(),
            json: true,
            output_target: target,
            ..NativeSearchConfig::default()
        })
        .expect("parallel json search must succeed");
        assert_eq!(stats.total_matches, 1, "roots={roots:?}");
        assert_eq!(stats.matched_files, 1, "roots={roots:?}");
        assert_eq!(stats.matches.len(), 1, "roots={roots:?}");
        let payload: Value =
            serde_json::from_str(&read_buffer(&buffer)).expect("valid JSON envelope");
        assert_eq!(payload["total_matches"], 1, "payload={payload}");
        assert_eq!(payload["total_files"], 1, "payload={payload}");
        assert_eq!(payload["matches"].as_array().unwrap().len(), 1);
        assert_eq!(payload["matched_file_paths"].as_array().unwrap().len(), 1);

        // 2. Native collection path (max_count: Some(10))
        let (target, _buffer) = buffer_target();
        let stats = run_native_search(NativeSearchConfig {
            pattern: "UNIQUE".to_string(),
            paths: roots.clone(),
            json: true,
            max_count: Some(10),
            output_target: target,
            ..NativeSearchConfig::default()
        })
        .expect("collection json search must succeed");
        assert_eq!(stats.total_matches, 1, "collection roots={roots:?}");
        assert_eq!(stats.matched_files, 1, "collection roots={roots:?}");
        assert_eq!(stats.matches.len(), 1, "collection roots={roots:?}");

        // 3. Native parallel plain streaming path
        let (target, buffer) = buffer_target();
        let stats = run_native_search(NativeSearchConfig {
            pattern: "UNIQUE".to_string(),
            paths: roots.clone(),
            output_target: target,
            ..NativeSearchConfig::default()
        })
        .expect("parallel plain streaming search must succeed");
        assert_eq!(stats.total_matches, 1, "plain roots={roots:?}");
        assert_eq!(stats.matched_files, 1, "plain roots={roots:?}");
        assert_eq!(read_buffer(&buffer).lines().count(), 1);

        // 4. Native parallel NDJSON streaming path
        let (target, buffer) = buffer_target();
        let stats = run_native_search(NativeSearchConfig {
            pattern: "UNIQUE".to_string(),
            paths: roots.clone(),
            ndjson: true,
            output_target: target,
            ..NativeSearchConfig::default()
        })
        .expect("parallel ndjson search must succeed");
        assert_eq!(stats.total_matches, 1, "ndjson roots={roots:?}");
        assert_eq!(stats.matched_files, 1, "ndjson roots={roots:?}");
        assert_eq!(read_buffer(&buffer).lines().count(), 1);
    }

    // 5. CLI end-to-end JSON & NDJSON with overlapping relative roots
    let json_out = run_tg(
        dir.path(),
        &["search", "--json", "UNIQUE", "parent", "parent/child"],
    );
    assert_eq!(
        json_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&json_out.stdout),
        String::from_utf8_lossy(&json_out.stderr)
    );
    let payload: Value = serde_json::from_slice(&json_out.stdout).unwrap();
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(payload["total_files"], 1, "payload={payload}");
    assert_eq!(payload["matches"].as_array().unwrap().len(), 1);

    let ndjson_out = run_tg(
        dir.path(),
        &["search", "--ndjson", "UNIQUE", "parent", "parent/./child"],
    );
    assert_eq!(ndjson_out.status.code(), Some(0));
    let ndjson_lines: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(ndjson_lines.len(), 1, "lines={ndjson_lines:?}");

    let multi_out = run_tg(
        dir.path(),
        &[
            "search",
            "--json",
            "-F",
            "-e",
            "UNIQUE",
            "-e",
            "ABSENT",
            "parent",
            "parent/./child",
        ],
    );
    assert_eq!(multi_out.status.code(), Some(0));
    let multi_payload: Value = serde_json::from_slice(&multi_out.stdout).unwrap();
    assert_eq!(multi_payload["total_matches"], 1, "payload={multi_payload}");
    assert_eq!(multi_payload["total_files"], 1, "payload={multi_payload}");
    assert_eq!(multi_payload["matches"].as_array().unwrap().len(), 1);
}

#[test]
fn c7_08_overlapping_roots_preserve_max_depth_and_distinct_matches() {
    let dir = tempdir().unwrap();
    let parent = dir.path().join("parent");
    let child = parent.join("sub").join("child");
    fs::create_dir_all(&child).unwrap();
    let top_file = parent.join("top.txt");
    let deep_file = child.join("deep.txt");
    fs::write(&top_file, "UNIQUE top\n").unwrap();
    fs::write(&deep_file, "UNIQUE deep\n").unwrap();

    // Control arm: parent with max_depth=1 misses deep.txt, so child root MUST still be walked.
    // Neither root may be naively pruned in split_search_inputs.
    for max_count in [None, Some(10)] {
        let (target, _buffer) = buffer_target();
        let stats = run_native_search(NativeSearchConfig {
            pattern: "UNIQUE".to_string(),
            paths: vec![parent.clone(), child.clone()],
            max_depth: Some(1),
            max_count,
            json: true,
            output_target: target,
            ..NativeSearchConfig::default()
        })
        .expect("max_depth search must succeed");
        assert_eq!(stats.total_matches, 2, "max_count={max_count:?}");
        assert_eq!(stats.matched_files, 2, "max_count={max_count:?}");
        assert_eq!(stats.matches.len(), 2, "max_count={max_count:?}");
    }

    // Positive control: distinct files across overlapping roots without max_depth are each counted once
    let (target, _buffer) = buffer_target();
    let stats = run_native_search(NativeSearchConfig {
        pattern: "UNIQUE".to_string(),
        paths: vec![parent, child],
        json: true,
        output_target: target,
        ..NativeSearchConfig::default()
    })
    .expect("unbounded overlapping search must succeed");
    assert_eq!(stats.total_matches, 2);
    assert_eq!(stats.matched_files, 2);
    assert_eq!(stats.matches.len(), 2);
    let mut matched_names: Vec<String> = stats
        .matches
        .iter()
        .map(|m| {
            PathBuf::from(&m.path)
                .file_name()
                .unwrap()
                .to_string_lossy()
                .into_owned()
        })
        .collect();
    matched_names.sort();
    assert_eq!(matched_names, vec!["deep.txt", "top.txt"]);
}

#[test]
fn c7_15_smart_case_regex_escapes_do_not_force_case_sensitivity() {
    let dir = tempdir().unwrap();
    let doc = dir.path().join("architecture.md");
    fs::write(&doc, "# Architecture\nxyz FOO\n- BAR\n").unwrap();

    for (pattern, expected_line) in [
        (r"^#\S* architecture", "# Architecture"),
        (r"\D+ foo", "xyz FOO"),
        (r"\W+ bar", "- BAR"),
    ] {
        let (target, _buffer) = buffer_target();
        let stats = run_native_search(NativeSearchConfig {
            pattern: pattern.to_string(),
            paths: vec![doc.clone()],
            smart_case: true,
            json: true,
            output_target: target,
            ..NativeSearchConfig::default()
        })
        .expect("smart_case regex search must succeed");
        assert_eq!(stats.total_matches, 1, "pattern={pattern}");
        assert_eq!(
            std::str::from_utf8(&stats.matches[0].raw).unwrap(),
            expected_line,
            "pattern={pattern}"
        );
    }

    let cli_out = run_tg(
        dir.path(),
        &[
            "search",
            "--json",
            "-S",
            r"^#\S* architecture",
            "architecture.md",
        ],
    );
    assert_eq!(
        cli_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&cli_out.stdout),
        String::from_utf8_lossy(&cli_out.stderr)
    );
    let payload: Value = serde_json::from_slice(&cli_out.stdout).unwrap();
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(payload["matches"][0]["text"], "# Architecture");
}

#[test]
fn c7_15_smart_case_controls_uppercase_literals_overrides_and_multipattern() {
    let dir = tempdir().unwrap();
    let lower_only = dir.path().join("lower.txt");
    fs::write(
        &lower_only,
        "# architecture\nalpha\nALPHA\n\\s literal\n\\S literal\n",
    )
    .unwrap();

    // 1. Negative control: literal uppercase 'A' in regex forces case-sensitivity under smart_case
    let (target, _buffer) = buffer_target();
    let stats = run_native_search(NativeSearchConfig {
        pattern: r"\S+ Architecture".to_string(),
        paths: vec![lower_only.clone()],
        smart_case: true,
        json: true,
        output_target: target,
        ..NativeSearchConfig::default()
    })
    .unwrap();
    assert_eq!(stats.total_matches, 0);

    // 2. Negative control: smart_case=false, ignore_case=false stays case-sensitive
    let (target, _buffer) = buffer_target();
    let upper_only = dir.path().join("upper.txt");
    fs::write(&upper_only, "# Architecture\n").unwrap();
    let stats = run_native_search(NativeSearchConfig {
        pattern: r"^#\S* architecture".to_string(),
        paths: vec![upper_only.clone()],
        smart_case: false,
        ignore_case: false,
        json: true,
        output_target: target,
        ..NativeSearchConfig::default()
    })
    .unwrap();
    assert_eq!(stats.total_matches, 0);

    let cli_sensitive = run_tg(
        dir.path(),
        &["search", "--json", r"^#\S* architecture", "upper.txt"],
    );
    assert_eq!(cli_sensitive.status.code(), Some(1));

    // 3. The library lets ignore_case win when both are set. On the command line the last of
    //    -i and -S wins, as in rg.
    let (target, _buffer) = buffer_target();
    let stats = run_native_search(NativeSearchConfig {
        pattern: r"\S+ Architecture".to_string(),
        paths: vec![lower_only.clone()],
        ignore_case: true,
        smart_case: true,
        json: true,
        output_target: target,
        ..NativeSearchConfig::default()
    })
    .unwrap();
    assert_eq!(stats.total_matches, 1);

    let cli_insensitive = run_tg(
        dir.path(),
        &[
            "search",
            "--json",
            "-S",
            "-i",
            r"\S+ Architecture",
            "lower.txt",
        ],
    );
    assert_eq!(cli_insensitive.status.code(), Some(0));
    let cli_smart_last = run_tg(
        dir.path(),
        &[
            "search",
            "--json",
            "-i",
            "-S",
            r"\S+ Architecture",
            "lower.txt",
        ],
    );
    assert_eq!(cli_smart_last.status.code(), Some(1));

    // 4. Fixed-strings -F -S treats \S as literal uppercase 'S' -> case-sensitive
    let (target, _buffer) = buffer_target();
    let stats = run_native_search(NativeSearchConfig {
        pattern: r"\S literal".to_string(),
        paths: vec![lower_only.clone()],
        fixed_strings: true,
        smart_case: true,
        json: true,
        output_target: target,
        ..NativeSearchConfig::default()
    })
    .unwrap();
    assert_eq!(stats.total_matches, 1);
    assert_eq!(stats.matches[0].raw, br"\S literal".to_vec());

    // 5. Documented multi-pattern policy (CONTRACTS.md): case-sensitive if any pattern contains uppercase
    let (target, _buffer) = buffer_target();
    let stats = run_native_search(NativeSearchConfig {
        pattern: "alpha".to_string(),
        patterns: vec!["alpha".to_string(), "BETA".to_string()],
        paths: vec![lower_only],
        smart_case: true,
        json: true,
        output_target: target,
        ..NativeSearchConfig::default()
    })
    .unwrap();
    assert_eq!(stats.total_matches, 1);
    assert_eq!(stats.matches[0].raw, b"alpha".to_vec());
}
