use std::fs;
use std::process::Command;

use serde_json::Value;
use tempfile::tempdir;

#[test]
fn multi_pattern_ndjson_text_keeps_line_order_and_fast_path() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("text.txt");
    fs::write(&path, "beta\nalpha\n").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "search",
            "--cpu",
            "--fixed-strings",
            "--ndjson",
            "-e",
            "alpha",
            "-e",
            "beta",
        ])
        .arg(&path)
        .env("TG_TEST_NATIVE_SEARCH_FORCE_ERROR", "sequential path used")
        .output()
        .unwrap();

    assert!(output.status.success());
    let records: Vec<Value> = String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(records[0]["line"], 1);
    assert_eq!(records[0]["pattern_id"], 1);
    assert_eq!(records[1]["line"], 2);
    assert_eq!(records[1]["pattern_id"], 0);
}

#[test]
fn multi_pattern_binary_json_and_ndjson_report_count_and_routing() {
    let dir = tempdir().unwrap();
    let binary_path = dir.path().join("binary.bin");
    fs::write(&binary_path, b"\0needle other\0").unwrap();

    for format in ["--json", "--ndjson"] {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .arg("search")
            .arg("--cpu")
            .arg("--fixed-strings")
            .arg(format)
            .arg("-e")
            .arg("needle")
            .arg("-e")
            .arg("other")
            .arg(&binary_path)
            .output()
            .unwrap();

        assert!(
            output.status.success(),
            "format={format} status={:?}\nstdout={}\nstderr={}",
            output.status.code(),
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let payload: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(payload["binary_match_files"], 1);
        assert_eq!(payload["routing_backend"], "NativeCpuBackend");
        assert_eq!(payload["routing_reason"], "force_cpu");
        assert_eq!(payload["sidecar_used"], false);
        if format == "--json" {
            assert_eq!(payload["total_matches"], 0);
        } else {
            assert_eq!(payload["type"], "summary");
            assert_eq!(payload["total_matches"], 0);
        }
    }
}

fn run_tg_structured(
    format: &str,
    extra_args: &[&str],
    path: &std::path::Path,
) -> (Option<i32>, Value, Vec<Value>) {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("search")
        .arg("--cpu")
        .arg(format)
        .args(extra_args)
        .arg(path)
        .output()
        .unwrap();
    let stdout = String::from_utf8(output.stdout).unwrap();
    if format == "--json" {
        let payload: Value = serde_json::from_str(&stdout).unwrap();
        let matches = payload["matches"].as_array().unwrap().clone();
        (output.status.code(), payload, matches)
    } else {
        let records: Vec<Value> = stdout
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        let summary = records.last().unwrap().clone();
        assert_eq!(summary["type"], "summary");
        let matches = records[..records.len() - 1].to_vec();
        (output.status.code(), summary, matches)
    }
}

#[test]
fn multi_pattern_invert_match_and_max_count_cli_json_and_ndjson() {
    let dir = tempdir().unwrap();
    let mixed_path = dir.path().join("mixed.txt");
    let all_match_path = dir.path().join("all_match.txt");
    let dir_max = dir.path().join("max_dir");
    let invert_max_path = dir.path().join("invert_max.txt");
    let smart_case_path = dir.path().join("smart_case.txt");

    fs::write(&mixed_path, "alpha\nbeta\nother\n").unwrap();
    fs::write(&all_match_path, "alpha\nbeta\n").unwrap();
    fs::create_dir(&dir_max).unwrap();
    fs::write(dir_max.join("a.txt"), "alpha\nbeta\nother\n").unwrap();
    fs::write(dir_max.join("b.txt"), "alpha\nbeta\nother\n").unwrap();
    fs::write(&invert_max_path, "alpha\nother1\nother2\nbeta\n").unwrap();
    fs::write(&smart_case_path, "ALPHA\nalpha\nBeta\nbeta\n").unwrap();

    for format in ["--json", "--ndjson"] {
        // 1. -v -e alpha -e beta on mixed.txt -> only line 3 "other", no pattern_id/pattern_text
        let (code, summary, matches) =
            run_tg_structured(format, &["-v", "-e", "alpha", "-e", "beta"], &mixed_path);
        assert_eq!(code, Some(0));
        assert_eq!(summary["total_matches"], 1);
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0]["line"], 3);
        assert_eq!(matches[0]["text"], "other");
        assert!(matches[0].get("pattern_id").is_none());
        assert!(matches[0].get("pattern_text").is_none());

        // 2. -v -e alpha -e beta when all lines match -> exit 1 and 0 matches
        let (code, summary, matches) = run_tg_structured(
            format,
            &["-v", "-e", "alpha", "-e", "beta"],
            &all_match_path,
        );
        assert_eq!(code, Some(1));
        assert_eq!(summary["total_matches"], 0);
        assert!(matches.is_empty());

        // 3. -m 1 -e alpha -e beta across two files -> 1 match per file (total 2)
        let (code, summary, matches) =
            run_tg_structured(format, &["-m", "1", "-e", "alpha", "-e", "beta"], &dir_max);
        assert_eq!(code, Some(0));
        assert_eq!(summary["total_matches"], 2);
        if format == "--json" {
            assert_eq!(summary["total_files"], 2);
        }
        assert_eq!(matches.len(), 2);
        for matched in &matches {
            assert_eq!(matched["line"], 1);
            assert_eq!(matched["text"], "alpha");
            assert_eq!(matched["pattern_id"], 0);
            assert_eq!(matched["pattern_text"], "alpha");
        }

        // 4. -v -m 1 -e alpha -e beta -> 1 match (line 2 "other1"), no pattern_id/pattern_text
        let (code, summary, matches) = run_tg_structured(
            format,
            &["-v", "-m", "1", "-e", "alpha", "-e", "beta"],
            &invert_max_path,
        );
        assert_eq!(code, Some(0));
        assert_eq!(summary["total_matches"], 1);
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0]["line"], 2);
        assert_eq!(matches[0]["text"], "other1");
        assert!(matches[0].get("pattern_id").is_none());
        assert!(matches[0].get("pattern_text").is_none());

        // 5. -S -e alpha -e Beta -> uppercase in second pattern disables case-insensitivity for all
        let (code, summary, matches) = run_tg_structured(
            format,
            &["-S", "-e", "alpha", "-e", "Beta"],
            &smart_case_path,
        );
        assert_eq!(code, Some(0));
        assert_eq!(summary["total_matches"], 2);
        assert_eq!(matches.len(), 2);
        assert_eq!(matches[0]["line"], 2);
        assert_eq!(matches[0]["text"], "alpha");
        assert_eq!(matches[0]["pattern_id"], 0);
        assert_eq!(matches[1]["line"], 3);
        assert_eq!(matches[1]["text"], "Beta");
        assert_eq!(matches[1]["pattern_id"], 1);
    }
}

#[test]
fn multi_pattern_invert_match_binary_json_and_ndjson_report_binary_match() {
    let dir = tempdir().unwrap();
    let binary_path = dir.path().join("binary.bin");
    fs::write(&binary_path, b"\0alpha\0payload").unwrap();

    for format in ["--json", "--ndjson"] {
        let (code, summary, matches) = run_tg_structured(
            format,
            &["-v", "-e", "absent1", "-e", "absent2"],
            &binary_path,
        );
        assert_eq!(code, Some(0));
        assert_eq!(summary["total_matches"], 0);
        assert_eq!(summary["binary_match_files"], 1);
        assert!(matches.is_empty());

        let (code, summary, matches) = run_tg_structured(
            format,
            &["-v", "-e", "alpha", "-e", "absent2"],
            &binary_path,
        );
        assert_eq!(code, Some(1));
        assert_eq!(summary["total_matches"], 0);
        assert!(
            summary.get("binary_match_files").is_none() || summary["binary_match_files"] == 0,
            "unexpected binary_match_files in {summary}"
        );
        assert!(matches.is_empty());
    }
}

#[test]
fn multi_pattern_replace_cli_json_and_ndjson_keep_pattern_metadata() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("replace.rs");
    fs::write(&path, "use foo;\nsuper::bar();\n").unwrap();

    for format in ["--json", "--ndjson"] {
        let (code, summary, matches) = run_tg_structured(
            format,
            &["--replace", "X", "-e", "use", "-e", "super"],
            &path,
        );
        assert_eq!(code, Some(0));
        assert_eq!(summary["total_matches"], 2);
        assert_eq!(matches.len(), 2);
        assert_eq!(matches[0]["line"], 1);
        assert_eq!(matches[0]["text"], "X foo;");
        assert_eq!(matches[0]["pattern_id"], 0);
        assert_eq!(matches[0]["pattern_text"], "use");
        assert_eq!(matches[1]["line"], 2);
        assert_eq!(matches[1]["text"], "X::bar();");
        assert_eq!(matches[1]["pattern_id"], 1);
        assert_eq!(matches[1]["pattern_text"], "super");
    }
}
