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

#[test]
fn test_native_multi_pattern_plain_text_reports_binary_match_and_exits_zero() {
    let dir = tempdir().unwrap();
    let binary_path = dir.path().join("binary.bin");
    fs::write(
        &binary_path,
        b"MZ\x00\x00This program cannot be run in DOS mode\0",
    )
    .unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "--cpu", "-e", "This program", "-e", "nevermatch"])
        .arg(&binary_path)
        .env("TG_DISABLE_RG", "1")
        .output()
        .unwrap();

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(
        output.status.code(),
        Some(0),
        "expected exit 0, got {:?}\nstdout={stdout}\nstderr={stderr}",
        output.status.code()
    );
    assert!(
        stdout.contains("binary file matches"),
        "expected binary match notice in stdout, got: {stdout}"
    );
}

#[test]
fn test_native_multi_pattern_preserves_after_context_only_matching_and_multi_file_prefix() {
    let dir = tempdir().unwrap();
    let ctx_path = dir.path().join("ctx.txt");
    fs::write(
        &ctx_path,
        "alpha hit\ncontext_one\nother\nbeta hit\ncontext_two\n",
    )
    .unwrap();

    let ctx_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "--cpu", "-A", "1", "-e", "alpha", "-e", "beta"])
        .arg(&ctx_path)
        .env("TG_DISABLE_RG", "1")
        .output()
        .unwrap();
    let ctx_stdout = String::from_utf8_lossy(&ctx_out.stdout);
    assert_eq!(
        ctx_out.status.code(),
        Some(0),
        "-A 1 failed: stdout={ctx_stdout}\nstderr={}",
        String::from_utf8_lossy(&ctx_out.stderr)
    );
    assert!(
        ctx_stdout.contains("context_one") && ctx_stdout.contains("context_two"),
        "expected following context lines in stdout, got:\n{ctx_stdout}"
    );

    let only_path = dir.path().join("only.txt");
    fs::write(&only_path, "prefix alpha middle beta suffix\n").unwrap();
    let only_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "--cpu", "-o", "-e", "alpha", "-e", "beta"])
        .arg(&only_path)
        .env("TG_DISABLE_RG", "1")
        .output()
        .unwrap();
    let only_stdout = String::from_utf8_lossy(&only_out.stdout);
    assert_eq!(
        only_out.status.code(),
        Some(0),
        "-o failed: stdout={only_stdout}\nstderr={}",
        String::from_utf8_lossy(&only_out.stderr)
    );
    let only_lines: Vec<&str> = only_stdout.lines().map(str::trim).collect();
    assert_eq!(
        only_lines,
        vec!["alpha", "beta"],
        "expected only matched tokens, got:\n{only_stdout}"
    );

    let file1 = dir.path().join("file1.txt");
    let file2 = dir.path().join("file2.txt");
    fs::write(&file1, "alpha\n").unwrap();
    fs::write(&file2, "other\n").unwrap();

    let multi_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "--cpu", "-e", "alpha", "-e", "beta"])
        .arg(&file1)
        .arg(&file2)
        .env("TG_DISABLE_RG", "1")
        .output()
        .unwrap();
    let multi_stdout = String::from_utf8_lossy(&multi_out.stdout);
    assert_eq!(
        multi_out.status.code(),
        Some(0),
        "multi-file plain failed: stdout={multi_stdout}\nstderr={}",
        String::from_utf8_lossy(&multi_out.stderr)
    );
    let expected_prefix = format!("{}:", file1.display());
    assert!(
        multi_stdout.contains(&expected_prefix),
        "expected filename prefix {expected_prefix:?}, got:\n{multi_stdout}"
    );

    let count_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "--cpu", "-c", "-e", "alpha", "-e", "beta"])
        .arg(&file1)
        .arg(&file2)
        .env("TG_DISABLE_RG", "1")
        .output()
        .unwrap();
    let count_stdout = String::from_utf8_lossy(&count_out.stdout);
    assert_eq!(
        count_out.status.code(),
        Some(0),
        "multi-file -c failed: stdout={count_stdout}\nstderr={}",
        String::from_utf8_lossy(&count_out.stderr)
    );
    let expected_count_line = format!("{}:1", file1.display());
    let count_lines: Vec<&str> = count_stdout.lines().map(str::trim).collect();
    assert!(
        count_lines.contains(&expected_count_line.as_str()),
        "expected {expected_count_line:?} in count output, got:\n{count_stdout}"
    );
    assert!(
        !count_lines.contains(&"1"),
        "unexpected bare count '1' in count output:\n{count_stdout}"
    );
}

#[test]
fn test_native_multi_pattern_json_still_emits_pattern_id_and_binary_count() {
    let dir = tempdir().unwrap();
    let text_path = dir.path().join("text.txt");
    let binary_path = dir.path().join("binary.bin");
    fs::write(&text_path, "alpha\nbeta\n").unwrap();
    fs::write(&binary_path, b"\0alpha\0").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "--cpu", "--json", "-e", "alpha", "-e", "beta"])
        .arg(dir.path())
        .env("TG_DISABLE_RG", "1")
        .output()
        .unwrap();

    assert_eq!(
        output.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    let payload: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(payload["binary_match_files"], 1);
    let matches = payload["matches"].as_array().unwrap();
    assert_eq!(matches.len(), 2);
    assert_eq!(matches[0]["line"], 1);
    assert_eq!(matches[0]["pattern_id"], 0);
    assert_eq!(matches[0]["pattern_text"], "alpha");
    assert_eq!(matches[1]["line"], 2);
    assert_eq!(matches[1]["pattern_id"], 1);
    assert_eq!(matches[1]["pattern_text"], "beta");
}

#[test]
fn test_native_multi_pattern_plain_text_stdin_and_fixed_strings() {
    use std::io::Write;
    use std::process::Stdio;

    let mut child = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "--cpu", "-F", "-e", "a.b", "-e", "c+d"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env("TG_DISABLE_RG", "1")
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(b"axb\na.b\nccc\nc+d\n")
        .unwrap();
    let output = child.wait_with_output().unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert_eq!(
        output.status.code(),
        Some(0),
        "stdin -F multi-pattern failed: stdout={stdout}\nstderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    let lines: Vec<&str> = stdout.lines().map(str::trim).collect();
    assert_eq!(lines, vec!["a.b", "c+d"]);
}
