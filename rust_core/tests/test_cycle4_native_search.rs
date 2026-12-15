use std::io::Write;
use std::process::{Command, Output, Stdio};

use serde_json::Value;
use tempfile::tempdir;

fn run_tg_with_stdin(dir: &std::path::Path, args: &[&str], stdin_bytes: &[u8]) -> Output {
    run_tg_with_stdin_env(dir, args, stdin_bytes, &[])
}

fn run_tg_native_with_stdin(dir: &std::path::Path, args: &[&str], stdin_bytes: &[u8]) -> Output {
    run_tg_with_stdin_env(dir, args, stdin_bytes, &[("TG_DISABLE_RG", "1")])
}

fn run_tg_with_stdin_env(
    dir: &std::path::Path,
    args: &[&str],
    stdin_bytes: &[u8],
    envs: &[(&str, &str)],
) -> Output {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_tg"));
    cmd.current_dir(dir)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (key, value) in envs {
        cmd.env(key, value);
    }
    let mut child = cmd.spawn().expect("tg binary must spawn");
    child
        .stdin
        .take()
        .expect("stdin pipe must be available")
        .write_all(stdin_bytes)
        .expect("stdin bytes must be written");
    child.wait_with_output().expect("tg process must finish")
}

#[test]
fn test_native_json_search_reads_piped_stdin() {
    let dir = tempdir().unwrap();
    let out = run_tg_with_stdin(
        dir.path(),
        &["search", "--json", "needle"],
        b"needle\nother\n",
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "expected exit 0, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let payload: Value = serde_json::from_slice(&out.stdout).expect("valid JSON output");
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(payload["total_files"], 1, "payload={payload}");
    assert_eq!(payload["matches"][0]["text"], "needle", "payload={payload}");
    assert!(
        payload.get("path_was_defaulted").is_none(),
        "must not emit path_was_defaulted for stdin: {payload}"
    );
    assert!(
        payload.get("scope_note").is_none(),
        "must not emit scope_note for stdin: {payload}"
    );
}

#[test]
fn test_native_ndjson_and_positional_json_read_piped_stdin() {
    let dir = tempdir().unwrap();

    let ndjson_out = run_tg_with_stdin(dir.path(), &["search", "--ndjson", "needle"], b"needle\n");
    assert_eq!(
        ndjson_out.status.code(),
        Some(0),
        "ndjson status={:?}\nstdout={}\nstderr={}",
        ndjson_out.status.code(),
        String::from_utf8_lossy(&ndjson_out.stdout),
        String::from_utf8_lossy(&ndjson_out.stderr)
    );
    let ndjson_lines: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson line"))
        .collect();
    assert_eq!(ndjson_lines.len(), 1, "lines={ndjson_lines:?}");
    assert_eq!(ndjson_lines[0]["text"], "needle");

    let pos_out = run_tg_with_stdin(dir.path(), &["--json", "needle"], b"needle\n");
    assert_eq!(
        pos_out.status.code(),
        Some(0),
        "positional status={:?}\nstdout={}\nstderr={}",
        pos_out.status.code(),
        String::from_utf8_lossy(&pos_out.stdout),
        String::from_utf8_lossy(&pos_out.stderr)
    );
    let pos_payload: Value = serde_json::from_slice(&pos_out.stdout).expect("valid JSON output");
    assert_eq!(pos_payload["total_matches"], 1, "payload={pos_payload}");
    assert_eq!(
        pos_payload["matches"][0]["text"], "needle",
        "payload={pos_payload}"
    );
}

#[test]
fn test_native_json_search_stdin_no_match_exits_1_without_dir_scope_note() {
    let dir = tempdir().unwrap();
    let out = run_tg_with_stdin(dir.path(), &["search", "--json", "needle"], b"other\n");
    assert_eq!(
        out.status.code(),
        Some(1),
        "expected exit 1, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let payload: Value = serde_json::from_slice(&out.stdout).expect("valid JSON output");
    assert_eq!(payload["total_matches"], 0, "payload={payload}");
    assert!(
        payload.get("path_was_defaulted").is_none(),
        "stdin no-match must not emit path_was_defaulted: {payload}"
    );
    assert!(
        payload.get("scope_note").is_none(),
        "stdin no-match must not emit defaulted-directory scope_note: {payload}"
    );
}

#[test]
fn test_native_json_search_stdin_multi_pattern() {
    let dir = tempdir().unwrap();
    let out = run_tg_with_stdin(
        dir.path(),
        &["search", "--json", "-e", "alpha", "-e", "beta"],
        b"alpha\nbeta\n",
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "expected exit 0, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let payload: Value = serde_json::from_slice(&out.stdout).expect("valid JSON output");
    assert_eq!(payload["total_matches"], 2, "payload={payload}");
    assert_eq!(payload["matches"][0]["text"], "alpha", "payload={payload}");
    assert_eq!(
        payload["matches"][0]["pattern_text"], "alpha",
        "payload={payload}"
    );
    assert_eq!(payload["matches"][1]["text"], "beta", "payload={payload}");
    assert_eq!(
        payload["matches"][1]["pattern_text"], "beta",
        "payload={payload}"
    );
}

#[test]
fn test_native_json_search_explicit_dash_reads_piped_stdin() {
    let dir = tempdir().unwrap();
    let out = run_tg_with_stdin(
        dir.path(),
        &["search", "--json", "needle", "-"],
        b"needle\n",
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "expected exit 0, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let payload: Value = serde_json::from_slice(&out.stdout).expect("valid JSON output");
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(payload["matches"][0]["text"], "needle", "payload={payload}");
}

#[test]
fn test_native_index_with_piped_stdin_fails_closed() {
    let dir = tempdir().unwrap();
    let out = run_tg_with_stdin(
        dir.path(),
        &["search", "--index", "--json", "needle"],
        b"needle\n",
    );
    assert_eq!(
        out.status.code(),
        Some(2),
        "expected exit 2, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert!(
        combined.to_ascii_lowercase().contains("stdin"),
        "expected error mentioning stdin, got: {combined}"
    );
}

#[test]
fn test_native_gpu_and_files_with_piped_stdin_fail_closed() {
    let dir = tempdir().unwrap();

    let gpu_out = run_tg_with_stdin(
        dir.path(),
        &["search", "--gpu-device-ids", "0", "--json", "needle"],
        b"needle\n",
    );
    assert_eq!(
        gpu_out.status.code(),
        Some(2),
        "gpu stdin status={:?}\nstdout={}\nstderr={}",
        gpu_out.status.code(),
        String::from_utf8_lossy(&gpu_out.stdout),
        String::from_utf8_lossy(&gpu_out.stderr)
    );
    let gpu_combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&gpu_out.stdout),
        String::from_utf8_lossy(&gpu_out.stderr)
    );
    assert!(
        gpu_combined.to_ascii_lowercase().contains("stdin"),
        "expected GPU error mentioning stdin, got: {gpu_combined}"
    );

    let pos_gpu_out = run_tg_with_stdin(
        dir.path(),
        &["--gpu-device-ids", "0", "--json", "needle"],
        b"needle\n",
    );
    assert_eq!(pos_gpu_out.status.code(), Some(2));

    let files_out = run_tg_with_stdin(dir.path(), &["search", "--files", "-"], b"needle\n");
    assert_eq!(
        files_out.status.code(),
        Some(2),
        "files stdin status={:?}\nstdout={}\nstderr={}",
        files_out.status.code(),
        String::from_utf8_lossy(&files_out.stdout),
        String::from_utf8_lossy(&files_out.stderr)
    );
    let files_combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&files_out.stdout),
        String::from_utf8_lossy(&files_out.stderr)
    );
    assert!(
        files_combined.to_ascii_lowercase().contains("stdin"),
        "expected --files error mentioning stdin, got: {files_combined}"
    );
}

#[test]
fn test_native_stdin_flags_and_non_utf8_handling() {
    let dir = tempdir().unwrap();

    // Fixed multi-pattern on stdin
    let fixed_multi = run_tg_with_stdin(
        dir.path(),
        &["search", "--json", "-F", "-e", "alpha", "-e", "beta"],
        b"alpha\nbeta\n",
    );
    assert_eq!(fixed_multi.status.code(), Some(0));
    let fixed_payload: Value = serde_json::from_slice(&fixed_multi.stdout).unwrap();
    assert_eq!(fixed_payload["total_matches"], 2);

    // Invert match + max-count on stdin
    let invert_max = run_tg_with_stdin(
        dir.path(),
        &["search", "--json", "-v", "-m", "1", "skip"],
        b"skip\nkeep1\nkeep2\n",
    );
    assert_eq!(invert_max.status.code(), Some(0));
    let invert_payload: Value = serde_json::from_slice(&invert_max.stdout).unwrap();
    assert_eq!(invert_payload["total_matches"], 1);
    assert_eq!(invert_payload["matches"][0]["text"], "keep1");

    // Replace on stdin JSON
    let replace_out = run_tg_with_stdin(
        dir.path(),
        &["search", "--json", "-r", "REPL", "needle"],
        b"prefix needle suffix\n",
    );
    assert_eq!(replace_out.status.code(), Some(0));
    let replace_payload: Value = serde_json::from_slice(&replace_out.stdout).unwrap();
    assert_eq!(replace_payload["matches"][0]["text"], "prefix REPL suffix");

    // Non-UTF-8 bytes on stdin JSON uses base64 `bytes` field
    let non_utf8_out = run_tg_with_stdin(
        dir.path(),
        &["search", "--json", "needle"],
        b"needle-\xff\n",
    );
    assert_eq!(non_utf8_out.status.code(), Some(0));
    let non_utf8_payload: Value = serde_json::from_slice(&non_utf8_out.stdout).unwrap();
    assert_eq!(non_utf8_payload["total_matches"], 1);
    assert!(non_utf8_payload["matches"][0].get("text").is_none());
    assert!(non_utf8_payload["matches"][0]["bytes"].is_string());

    // Plain CPU count + context on stdin
    let count_out = run_tg_with_stdin(
        dir.path(),
        &["search", "--cpu", "-c", "needle"],
        b"needle\nother\nneedle\n",
    );
    assert_eq!(count_out.status.code(), Some(0));
    assert_eq!(String::from_utf8_lossy(&count_out.stdout).trim(), "2");

    let ctx_out = run_tg_with_stdin(
        dir.path(),
        &["search", "--cpu", "-C", "1", "needle"],
        b"before\nneedle\nafter\n",
    );
    assert_eq!(ctx_out.status.code(), Some(0));
    let ctx_text = String::from_utf8_lossy(&ctx_out.stdout);
    assert!(ctx_text.contains("before"), "ctx_text={ctx_text}");
    assert!(ctx_text.contains("needle"), "ctx_text={ctx_text}");
    assert!(ctx_text.contains("after"), "ctx_text={ctx_text}");
}

#[test]
fn test_literal_json_pattern_after_double_dash_with_heading_succeeds() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("sample.txt");
    std::fs::write(&fixture, "before\nuse --json for output\nafter\n").unwrap();

    let out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--heading",
            "-F",
            "--",
            "--json",
            fixture.to_str().unwrap(),
        ])
        .output()
        .expect("tg binary must run");

    assert_eq!(
        out.status.code(),
        Some(0),
        "expected exit 0, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(
        stdout.contains("use --json for output"),
        "expected literal `--json` match line in stdout, got: {stdout}"
    );
}

#[test]
fn test_literal_json_pattern_via_regexp_flag_with_heading_succeeds() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("sample.txt");
    std::fs::write(&fixture, "before\nuse --json for output\nafter\n").unwrap();

    let out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--heading",
            "-F",
            "-e",
            "--json",
            fixture.to_str().unwrap(),
        ])
        .output()
        .expect("tg binary must run");

    assert_eq!(
        out.status.code(),
        Some(0),
        "expected exit 0, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(
        stdout.contains("use --json for output"),
        "expected literal `--json` match line in stdout, got: {stdout}"
    );
}

#[test]
fn test_real_json_flag_before_double_dash_with_heading_still_rejected() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("sample.txt");
    std::fs::write(&fixture, "needle\n").unwrap();

    let out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--json",
            "--heading",
            "-F",
            "--",
            "needle",
            fixture.to_str().unwrap(),
        ])
        .output()
        .expect("tg binary must run");

    assert_eq!(
        out.status.code(),
        Some(2),
        "expected exit 2, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let payload: Value = serde_json::from_slice(&out.stdout).expect("valid JSON error payload");
    assert_eq!(payload["error"], "unsupported_flag", "payload={payload}");
}

#[test]
fn test_format_rg_after_double_dash_does_not_suppress_real_conflict() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("sample.txt");
    std::fs::write(&fixture, "--format rg\n").unwrap();

    let out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--json",
            "--heading",
            "--",
            "--format",
            "rg",
            fixture.to_str().unwrap(),
        ])
        .output()
        .expect("tg binary must run");

    assert_eq!(
        out.status.code(),
        Some(2),
        "expected exit 2, got {:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let payload: Value = serde_json::from_slice(&out.stdout).expect("valid JSON error payload");
    assert_eq!(payload["error"], "unsupported_flag", "payload={payload}");
}

#[test]
fn test_native_binary_stdin_match_after_nul_exits_zero_across_modes() {
    let dir = tempdir().unwrap();
    let payload = b"\0needle\n";

    // Plain CPU
    let plain = run_tg_native_with_stdin(dir.path(), &["search", "--cpu", "needle"], payload);
    assert_eq!(
        plain.status.code(),
        Some(0),
        "plain binary stdin failed: status={:?}\nstdout={}\nstderr={}",
        plain.status.code(),
        String::from_utf8_lossy(&plain.stdout),
        String::from_utf8_lossy(&plain.stderr)
    );
    assert!(
        String::from_utf8_lossy(&plain.stdout).contains("binary file matches"),
        "expected binary notice on plain stdout: {}",
        String::from_utf8_lossy(&plain.stdout)
    );

    // Count CPU
    let count = run_tg_native_with_stdin(dir.path(), &["search", "--cpu", "-c", "needle"], payload);
    assert_eq!(
        count.status.code(),
        Some(0),
        "count binary stdin failed: status={:?}\nstdout={}\nstderr={}",
        count.status.code(),
        String::from_utf8_lossy(&count.stdout),
        String::from_utf8_lossy(&count.stderr)
    );
    assert!(
        String::from_utf8_lossy(&count.stdout).contains("binary file matches"),
        "expected binary notice on count stdout: {}",
        String::from_utf8_lossy(&count.stdout)
    );

    // Context CPU (-A 1)
    let ctx = run_tg_native_with_stdin(
        dir.path(),
        &["search", "--cpu", "-A", "1", "needle"],
        payload,
    );
    assert_eq!(
        ctx.status.code(),
        Some(0),
        "context binary stdin failed: status={:?}\nstdout={}\nstderr={}",
        ctx.status.code(),
        String::from_utf8_lossy(&ctx.stdout),
        String::from_utf8_lossy(&ctx.stderr)
    );
    assert!(
        String::from_utf8_lossy(&ctx.stdout).contains("binary file matches"),
        "expected binary notice on context stdout: {}",
        String::from_utf8_lossy(&ctx.stdout)
    );

    // JSON
    let json_out = run_tg_native_with_stdin(dir.path(), &["search", "--json", "needle"], payload);
    assert_eq!(
        json_out.status.code(),
        Some(0),
        "json binary stdin failed: status={:?}\nstdout={}\nstderr={}",
        json_out.status.code(),
        String::from_utf8_lossy(&json_out.stdout),
        String::from_utf8_lossy(&json_out.stderr)
    );
    let json_val: Value = serde_json::from_slice(&json_out.stdout).expect("valid JSON output");
    assert_eq!(
        json_val["binary_match_files"], 1,
        "expected binary_match_files == 1, got {json_val}"
    );

    // NDJSON
    let ndjson_out =
        run_tg_native_with_stdin(dir.path(), &["search", "--ndjson", "needle"], payload);
    assert_eq!(
        ndjson_out.status.code(),
        Some(0),
        "ndjson binary stdin failed: status={:?}\nstdout={}\nstderr={}",
        ndjson_out.status.code(),
        String::from_utf8_lossy(&ndjson_out.stdout),
        String::from_utf8_lossy(&ndjson_out.stderr)
    );
    let ndjson_lines: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson line"))
        .collect();
    assert!(
        ndjson_lines
            .iter()
            .any(|v| v["type"] == "summary" && v["binary_match_files"] == 1),
        "expected ndjson summary with binary_match_files == 1, got {ndjson_lines:?}"
    );

    // Multi-pattern JSON
    let multi_json = run_tg_native_with_stdin(
        dir.path(),
        &["search", "--json", "-e", "needle", "-e", "other"],
        payload,
    );
    assert_eq!(
        multi_json.status.code(),
        Some(0),
        "multi-pattern json binary stdin failed: status={:?}\nstdout={}\nstderr={}",
        multi_json.status.code(),
        String::from_utf8_lossy(&multi_json.stdout),
        String::from_utf8_lossy(&multi_json.stderr)
    );
    let multi_val: Value = serde_json::from_slice(&multi_json.stdout).expect("valid JSON output");
    assert_eq!(
        multi_val["binary_match_files"], 1,
        "expected multi-pattern binary_match_files == 1, got {multi_val}"
    );
}

#[test]
fn test_native_binary_stdin_no_match_after_nul_exits_one() {
    let dir = tempdir().unwrap();
    let payload = b"\0other\n";

    let plain = run_tg_native_with_stdin(dir.path(), &["search", "--cpu", "needle"], payload);
    assert_eq!(
        plain.status.code(),
        Some(1),
        "expected exit 1 on non-matching binary stdin: stdout={}\nstderr={}",
        String::from_utf8_lossy(&plain.stdout),
        String::from_utf8_lossy(&plain.stderr)
    );

    let json_out = run_tg_native_with_stdin(dir.path(), &["search", "--json", "needle"], payload);
    assert_eq!(
        json_out.status.code(),
        Some(1),
        "expected exit 1 on non-matching json binary stdin: stdout={}\nstderr={}",
        String::from_utf8_lossy(&json_out.stdout),
        String::from_utf8_lossy(&json_out.stderr)
    );
    let json_val: Value = serde_json::from_slice(&json_out.stdout).expect("valid JSON output");
    assert!(
        json_val.get("binary_match_files").is_none(),
        "expected no binary_match_files when no match, got {json_val}"
    );
}

#[test]
fn test_consumed_value_for_in_flag_does_not_trigger_json_heading_conflict() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("sample.txt");
    std::fs::write(&fixture, "needle\n").unwrap();

    let out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--heading",
            "--in",
            "--json",
            "needle",
            fixture.to_str().unwrap(),
        ])
        .output()
        .expect("tg binary must run");

    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        !stdout.contains("unsupported_flag") && !stderr.contains("unsupported_flag"),
        "`--in --json` must treat `--json` as value of `--in`, not an active --json conflict with --heading; stdout={stdout}\nstderr={stderr}"
    );
}

#[test]
fn test_c5_f11_native_json_and_ndjson_only_matching_extracts_each_span() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("only.txt");
    std::fs::write(&fixture, "<img alt=\"tensor-grep\">\nbeta alpha\n").unwrap();

    let json_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--cpu",
            "--json",
            "-o",
            "(tensor-grep|alpha|beta)",
            fixture.to_str().unwrap(),
        ])
        .env("TG_DISABLE_RG", "1")
        .output()
        .expect("tg binary must run");
    assert_eq!(
        json_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&json_out.stdout),
        String::from_utf8_lossy(&json_out.stderr)
    );
    let payload: Value = serde_json::from_slice(&json_out.stdout).expect("valid JSON");
    assert_eq!(payload["total_matches"], 2, "payload={payload}");
    assert_eq!(
        payload["match_counts_by_file"][fixture.to_str().unwrap()],
        2,
        "payload={payload}"
    );
    let texts: Vec<&str> = payload["matches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["text"].as_str().unwrap())
        .collect();
    assert_eq!(texts, vec!["tensor-grep", "beta", "alpha"]);
    assert_eq!(payload["matches"][0]["line"], 1);
    assert_eq!(payload["matches"][1]["line"], 2);
    assert_eq!(payload["matches"][2]["line"], 2);
    assert!(payload["matches"][0].get("kind").is_none());

    let ndjson_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--cpu",
            "--ndjson",
            "-o",
            "(tensor-grep|alpha|beta)",
            fixture.to_str().unwrap(),
        ])
        .env("TG_DISABLE_RG", "1")
        .output()
        .expect("tg binary must run");
    assert_eq!(ndjson_out.status.code(), Some(0));
    let ndjson_lines: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    let ndjson_texts: Vec<&str> = ndjson_lines
        .iter()
        .map(|m| m["text"].as_str().unwrap())
        .collect();
    assert_eq!(ndjson_texts, vec!["tensor-grep", "beta", "alpha"]);
}

#[test]
fn test_c5_f11_native_json_and_ndjson_emit_context_without_inflating_counts() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("ctx.txt");
    std::fs::write(&fixture, "before\nneedle\nafter1\nafter2\n").unwrap();

    let json_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--cpu",
            "--json",
            "-A",
            "2",
            "needle",
            fixture.to_str().unwrap(),
        ])
        .env("TG_DISABLE_RG", "1")
        .output()
        .expect("tg binary must run");
    assert_eq!(json_out.status.code(), Some(0));
    let payload: Value = serde_json::from_slice(&json_out.stdout).expect("valid JSON");
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(payload["total_files"], 1, "payload={payload}");
    assert_eq!(
        payload["match_counts_by_file"][fixture.to_str().unwrap()],
        1,
        "payload={payload}"
    );
    let matches = payload["matches"].as_array().unwrap();
    assert_eq!(matches.len(), 3, "payload={payload}");
    assert_eq!(matches[0]["line"], 2);
    assert_eq!(matches[0]["text"], "needle");
    assert!(matches[0].get("kind").is_none());
    assert_eq!(matches[1]["line"], 3);
    assert_eq!(matches[1]["text"], "after1");
    assert_eq!(matches[1]["kind"], "context");
    assert_eq!(matches[2]["line"], 4);
    assert_eq!(matches[2]["text"], "after2");
    assert_eq!(matches[2]["kind"], "context");

    let ndjson_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--cpu",
            "--ndjson",
            "-B",
            "1",
            "-A",
            "1",
            "needle",
            fixture.to_str().unwrap(),
        ])
        .env("TG_DISABLE_RG", "1")
        .output()
        .expect("tg binary must run");
    assert_eq!(ndjson_out.status.code(), Some(0));
    let ndjson_lines: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(ndjson_lines.len(), 3, "lines={ndjson_lines:?}");
    assert_eq!(ndjson_lines[0]["line"], 1);
    assert_eq!(ndjson_lines[0]["text"], "before");
    assert_eq!(ndjson_lines[0]["kind"], "context");
    assert_eq!(ndjson_lines[1]["line"], 2);
    assert_eq!(ndjson_lines[1]["text"], "needle");
    assert!(ndjson_lines[1].get("kind").is_none());
    assert_eq!(ndjson_lines[2]["line"], 3);
    assert_eq!(ndjson_lines[2]["text"], "after1");
    assert_eq!(ndjson_lines[2]["kind"], "context");
}

#[test]
fn test_c5_f11_native_invert_match_with_only_matching_emits_full_lines() {
    let dir = tempdir().unwrap();
    let fixture = dir.path().join("invert_only.txt");
    std::fs::write(&fixture, "skip me\nkeep alpha\nkeep beta\n").unwrap();

    // File JSON with -v -o -m 1
    let file_json = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--cpu",
            "--json",
            "-v",
            "-o",
            "-m",
            "1",
            "skip",
            fixture.to_str().unwrap(),
        ])
        .env("TG_DISABLE_RG", "1")
        .output()
        .expect("tg binary must run");
    assert_eq!(file_json.status.code(), Some(0));
    let payload: Value = serde_json::from_slice(&file_json.stdout).expect("valid JSON");
    assert_eq!(payload["total_matches"], 1, "payload={payload}");
    assert_eq!(payload["matches"].as_array().unwrap().len(), 1);
    assert_eq!(payload["matches"][0]["text"], "keep alpha");
    assert_eq!(payload["matches"][0]["line"], 2);

    // File NDJSON with -v -o
    let file_ndjson = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args([
            "search",
            "--cpu",
            "--ndjson",
            "-v",
            "-o",
            "skip",
            fixture.to_str().unwrap(),
        ])
        .env("TG_DISABLE_RG", "1")
        .output()
        .expect("tg binary must run");
    assert_eq!(file_ndjson.status.code(), Some(0));
    let file_ndjson_lines: Vec<Value> = String::from_utf8_lossy(&file_ndjson.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    let file_texts: Vec<&str> = file_ndjson_lines
        .iter()
        .map(|m| m["text"].as_str().unwrap())
        .collect();
    assert_eq!(file_texts, vec!["keep alpha", "keep beta"]);

    // Stdin JSON with -v -o -m 1
    let stdin_json = run_tg_native_with_stdin(
        dir.path(),
        &["search", "--cpu", "--json", "-v", "-o", "-m", "1", "skip"],
        b"skip\nkeep1\nkeep2\n",
    );
    assert_eq!(stdin_json.status.code(), Some(0));
    let stdin_payload: Value = serde_json::from_slice(&stdin_json.stdout).expect("valid JSON");
    assert_eq!(stdin_payload["total_matches"], 1, "payload={stdin_payload}");
    assert_eq!(stdin_payload["matches"][0]["text"], "keep1");

    // Stdin NDJSON with -v -o
    let stdin_ndjson = run_tg_native_with_stdin(
        dir.path(),
        &["search", "--cpu", "--ndjson", "-v", "-o", "skip"],
        b"skip\nkeep1\nkeep2\n",
    );
    assert_eq!(stdin_ndjson.status.code(), Some(0));
    let stdin_lines: Vec<Value> = String::from_utf8_lossy(&stdin_ndjson.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    let stdin_texts: Vec<&str> = stdin_lines
        .iter()
        .map(|m| m["text"].as_str().unwrap())
        .collect();
    assert_eq!(stdin_texts, vec!["keep1", "keep2"]);
}
