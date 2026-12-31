use std::fs;
use std::io::Write;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};

use serde_json::Value;
use tempfile::tempdir;
use tensor_grep_rs::native_search::{run_native_search, NativeOutputTarget, NativeSearchConfig};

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

fn run_tg_with_stdin(
    args: &[&str],
    current_dir: &std::path::Path,
    stdin_bytes: &[u8],
) -> std::process::Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(current_dir)
        .args(args)
        .env("TG_DISABLE_RG", "1")
        .env_remove("TG_SIDECAR_SCRIPT")
        .env_remove("TG_SIDECAR_PYTHON")
        .env("TG_TEST_CUDA_BEHAVIOR", "no-devices")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("tg binary must spawn");
    child
        .stdin
        .take()
        .expect("stdin pipe must exist")
        .write_all(stdin_bytes)
        .expect("stdin bytes must write");
    child.wait_with_output().expect("tg binary must finish")
}

#[test]
fn c8_06_single_pattern_json_count_only_matching_counts_occurrences() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("sample.txt");
    fs::write(&file, "the cat and the dog and the end\n").unwrap();
    let file_str = file.to_str().unwrap();

    let out = run_tg(
        &[
            "search", "--cpu", "--json", "-c", "-o", "-m", "1", "the", file_str,
        ],
        dir.path(),
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let payload: Value = serde_json::from_slice(&out.stdout).expect("valid JSON");
    assert_eq!(payload["total_matches"], 3, "payload={payload}");
    assert_eq!(payload["total_files"], 1, "payload={payload}");
    assert_eq!(
        payload["match_counts_by_file"][file_str], 3,
        "payload={payload}"
    );
    let matches = payload["matches"].as_array().unwrap();
    assert_eq!(matches.len(), 3, "payload={payload}");
}

#[test]
fn c8_06_single_pattern_ndjson_count_only_matching_summary_and_clean_file() {
    let dir = tempdir().unwrap();
    let text = dir.path().join("text.txt");
    let bin = dir.path().join("blob.bin");
    fs::write(&text, "alpha one alpha two alpha\n").unwrap();
    fs::write(&bin, b"alpha\0binary").unwrap();

    let out_dir = run_tg(
        &[
            "search",
            "--cpu",
            "--ndjson",
            "-c",
            "-o",
            "alpha",
            dir.path().to_str().unwrap(),
        ],
        dir.path(),
    );
    assert_eq!(
        out_dir.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&out_dir.stdout),
        String::from_utf8_lossy(&out_dir.stderr)
    );
    let records: Vec<Value> = String::from_utf8_lossy(&out_dir.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(records.len(), 4, "records={records:?}");
    let summary = records.last().unwrap();
    assert_eq!(summary["type"], "summary");
    assert_eq!(summary["total_matches"], 3, "summary={summary}");
    assert_eq!(summary["binary_match_files"], 1, "summary={summary}");

    let clean_out = run_tg(
        &[
            "search",
            "--cpu",
            "--ndjson",
            "-c",
            "-o",
            "alpha",
            text.to_str().unwrap(),
        ],
        dir.path(),
    );
    assert_eq!(clean_out.status.code(), Some(0));
    let clean_records: Vec<Value> = String::from_utf8_lossy(&clean_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(clean_records.len(), 3, "clean_records={clean_records:?}");
    assert!(clean_records.iter().all(|r| r["text"] == "alpha"));
}

#[test]
fn c8_06_multi_pattern_json_and_ndjson_count_only_matching_count_occurrences() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("multi.txt");
    fs::write(&file, "alpha beta alpha\n").unwrap();
    let file_str = file.to_str().unwrap();

    let json_out = run_tg(
        &[
            "search", "--cpu", "--json", "-c", "-o", "-e", "alpha", "-e", "beta", file_str,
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
    let payload: Value = serde_json::from_slice(&json_out.stdout).expect("valid JSON");
    assert_eq!(payload["total_matches"], 3, "payload={payload}");
    assert_eq!(
        payload["match_counts_by_file"][file_str], 3,
        "payload={payload}"
    );
    assert_eq!(payload["matches"].as_array().unwrap().len(), 3);

    let ndjson_out = run_tg(
        &[
            "search", "--cpu", "--ndjson", "-c", "-o", "-e", "alpha", "-e", "beta", file_str,
        ],
        dir.path(),
    );
    assert_eq!(ndjson_out.status.code(), Some(0));
    let records: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(records.len(), 4, "records={records:?}");
    assert_eq!(records[3]["type"], "summary");
    assert_eq!(records[3]["total_matches"], 3, "summary={}", records[3]);
}

#[test]
fn c8_06_negative_control_only_matching_without_count_preserves_line_counts() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("lines.txt");
    fs::write(&file, "alpha beta alpha\n").unwrap();
    let file_str = file.to_str().unwrap();

    let single = run_tg(
        &["search", "--cpu", "--json", "-o", "(alpha|beta)", file_str],
        dir.path(),
    );
    assert_eq!(single.status.code(), Some(0));
    let single_payload: Value = serde_json::from_slice(&single.stdout).unwrap();
    assert_eq!(single_payload["total_matches"], 1);
    assert_eq!(single_payload["match_counts_by_file"][file_str], 1);
    assert_eq!(single_payload["matches"].as_array().unwrap().len(), 3);

    let multi = run_tg(
        &[
            "search", "--cpu", "--json", "-o", "-e", "alpha", "-e", "beta", file_str,
        ],
        dir.path(),
    );
    assert_eq!(multi.status.code(), Some(0));
    let multi_payload: Value = serde_json::from_slice(&multi.stdout).unwrap();
    assert_eq!(multi_payload["total_matches"], 1);
    assert_eq!(multi_payload["match_counts_by_file"][file_str], 1);
    assert_eq!(multi_payload["matches"].as_array().unwrap().len(), 3);
}

#[test]
fn c8_06_negative_control_invert_match_count_only_matching_counts_lines() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("invert.txt");
    fs::write(&file, "hit one\nmiss alpha\nmiss beta\n").unwrap();
    let file_str = file.to_str().unwrap();

    let single = run_tg(
        &[
            "search", "--cpu", "--json", "-c", "-o", "-v", "hit", file_str,
        ],
        dir.path(),
    );
    assert_eq!(single.status.code(), Some(0));
    let single_payload: Value = serde_json::from_slice(&single.stdout).unwrap();
    assert_eq!(single_payload["total_matches"], 2);
    assert_eq!(single_payload["match_counts_by_file"][file_str], 2);

    let multi = run_tg(
        &[
            "search", "--cpu", "--json", "-c", "-o", "-v", "-e", "hit", "-e", "never", file_str,
        ],
        dir.path(),
    );
    assert_eq!(multi.status.code(), Some(0));
    let multi_payload: Value = serde_json::from_slice(&multi.stdout).unwrap();
    assert_eq!(multi_payload["total_matches"], 2);
    assert_eq!(multi_payload["match_counts_by_file"][file_str], 2);
}

#[test]
fn c8_06_negative_control_max_count_zero_returns_exit_1() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("zero.txt");
    fs::write(&file, "alpha beta alpha\n").unwrap();
    let file_str = file.to_str().unwrap();

    let json_out = run_tg(
        &[
            "search", "--cpu", "--json", "-c", "-o", "-m", "0", "alpha", file_str,
        ],
        dir.path(),
    );
    assert_eq!(json_out.status.code(), Some(1));
    let payload: Value = serde_json::from_slice(&json_out.stdout).unwrap();
    assert_eq!(payload["total_matches"], 0);
    assert!(payload["matches"].as_array().unwrap().is_empty());

    let plain_out = run_tg(
        &["search", "--cpu", "-c", "-o", "-m", "0", "alpha", file_str],
        dir.path(),
    );
    assert_eq!(plain_out.status.code(), Some(1));
}

#[test]
fn c8_06_direct_run_native_search_and_stdin_plain_count_only_matching() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("plain.txt");
    fs::write(&file, "alpha alpha alpha\nalpha\n").unwrap();

    let buffer = Arc::new(Mutex::new(Vec::new()));
    let stats = run_native_search(NativeSearchConfig {
        pattern: "alpha".to_string(),
        paths: vec![file],
        count: true,
        only_matching: true,
        output_target: NativeOutputTarget::Buffer(Arc::clone(&buffer)),
        ..NativeSearchConfig::default()
    })
    .expect("native plain -c -o must succeed");

    assert_eq!(stats.total_matches, 4, "stats={stats:?}");
    let printed = String::from_utf8(buffer.lock().unwrap().clone()).unwrap();
    assert_eq!(printed, "4\n");

    let stdin_plain = run_tg_with_stdin(
        &["search", "--cpu", "-c", "-o", "alpha", "-"],
        dir.path(),
        b"alpha alpha alpha\n",
    );
    assert_eq!(stdin_plain.status.code(), Some(0));
    assert_eq!(String::from_utf8_lossy(&stdin_plain.stdout), "3\n");

    let stdin_json = run_tg_with_stdin(
        &["search", "--cpu", "--json", "-c", "-o", "alpha", "-"],
        dir.path(),
        b"alpha alpha alpha\n",
    );
    assert_eq!(stdin_json.status.code(), Some(0));
    let stdin_payload: Value = serde_json::from_slice(&stdin_json.stdout).unwrap();
    assert_eq!(stdin_payload["total_matches"], 3, "payload={stdin_payload}");
}

#[test]
fn c8_06_multi_pattern_gpu_fallback_count_only_matching_counts_occurrences() {
    let dir = tempdir().unwrap();
    let file = dir.path().join("gpu_fallback.txt");
    fs::write(&file, "alpha beta alpha\n").unwrap();
    let file_str = file.to_str().unwrap();

    let json_out = run_tg(
        &[
            "search",
            "--gpu-device-ids",
            "0",
            "--json",
            "-c",
            "-o",
            "-e",
            "alpha",
            "-e",
            "beta",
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
    let payload: Value = serde_json::from_slice(&json_out.stdout).expect("valid JSON");
    assert_eq!(payload["total_matches"], 3, "payload={payload}");
    assert_eq!(
        payload["match_counts_by_file"][file_str], 3,
        "payload={payload}"
    );
    assert_eq!(payload["matches"].as_array().unwrap().len(), 3);

    let ndjson_out = run_tg(
        &[
            "search",
            "--gpu-device-ids",
            "0",
            "--ndjson",
            "-c",
            "-o",
            "-e",
            "alpha",
            "-e",
            "beta",
            file_str,
        ],
        dir.path(),
    );
    assert_eq!(
        ndjson_out.status.code(),
        Some(0),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&ndjson_out.stdout),
        String::from_utf8_lossy(&ndjson_out.stderr)
    );
    let records: Vec<Value> = String::from_utf8_lossy(&ndjson_out.stdout)
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid ndjson"))
        .collect();
    assert_eq!(records.len(), 4, "records={records:?}");
    assert_eq!(records[3]["type"], "summary");
    assert_eq!(records[3]["total_matches"], 3, "summary={}", records[3]);
}

/// `rg -c` prints nothing for a file without a match, also for a single file or stdin.
#[test]
fn count_names_no_file_without_a_match() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("hit.txt"), "needle\nneedle\n").unwrap();
    fs::write(dir.path().join("miss.txt"), "nothing\n").unwrap();
    let count = |args: &[&str]| {
        let out = run_tg(&[&["search", "-c"], args].concat(), dir.path());
        (
            out.status.code(),
            String::from_utf8(out.stdout).unwrap().replace('\\', "/"),
        )
    };

    for engine in ["--cpu", "--index"] {
        let (code, stdout) = count(&[engine, "needle", "."]);
        assert_eq!(code, Some(0), "{engine}");
        assert_eq!(stdout.lines().count(), 1, "{engine}: {stdout:?}");
        assert!(stdout.ends_with("hit.txt:2\n"), "{engine}: {stdout:?}");
        for args in [[engine, "needle", "miss.txt"], [engine, "absent", "."]] {
            assert_eq!(count(&args), (Some(1), String::new()), "{args:?}");
        }
    }

    let stdin = run_tg_with_stdin(&["search", "-c", "needle", "-"], dir.path(), b"nothing\n");
    assert_eq!(stdin.status.code(), Some(1));
    assert_eq!(String::from_utf8_lossy(&stdin.stdout), "");
}
