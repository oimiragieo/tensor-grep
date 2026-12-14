use std::io::Write;
use std::process::{Command, Output, Stdio};

use serde_json::Value;
use tempfile::tempdir;

fn run_tg_with_stdin(dir: &std::path::Path, args: &[&str], stdin_bytes: &[u8]) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("tg binary must spawn");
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
