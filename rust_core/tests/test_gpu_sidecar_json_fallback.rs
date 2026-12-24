use std::fs;
use std::process::Command;

use serde_json::Value;
use tempfile::tempdir;

#[test]
fn test_gpu_device_ids_json_cpu_fallback_emits_valid_json_envelope() {
    let dir = tempdir().unwrap();
    let sample = dir.path().join("sample.rs");
    fs::write(&sample, "fn gpu_routing_test() {}\n").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "search",
            "gpu_routing_test",
            sample.to_str().unwrap(),
            "--gpu-device-ids",
            "0",
            "--json",
        ])
        .env_remove("TG_SIDECAR_PYTHON")
        .env_remove("TG_SIDECAR_SCRIPT")
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "stdout={} stderr={}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(!output.stdout.is_empty(), "stdout must never be 0 B");
    let payload: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(payload["version"], 1);
    assert_eq!(payload["total_matches"], 1);
    assert_eq!(payload["requested_gpu_device_ids"], serde_json::json!([0]));
    assert_eq!(payload["gpu_proof"], false);
}

#[cfg(not(feature = "cuda"))]
#[test]
fn test_gpu_sidecar_no_match_exits_1_across_plain_json_ndjson_and_preserves_fallback_reason() {
    let dir = tempdir().unwrap();
    let sample = dir.path().join("sample.log");
    fs::write(&sample, "INFO ok\n").unwrap();

    let mock_no_match = dir.path().join("mock_no_match.py");
    fs::write(
        &mock_no_match,
        r#"import json, os, sys
req = json.loads(sys.stdin.buffer.read())
payload = req["payload"]
if payload.get("json"):
    out = json.dumps({
        "total_matches": 0,
        "total_files": 0,
        "routing_gpu_device_ids": [],
        "fallback_reason": "torch_regex_cpu_fallback",
        "matches": [],
    }) + "\n"
else:
    out = ""
sys.stdout.write(json.dumps({"stdout": out, "stderr": "", "exit_code": 1, "pid": os.getpid()}))
"#,
    )
    .unwrap();

    for mode in ["plain", "json", "ndjson"] {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_tg"));
        cmd.args(["search", "--gpu-device-ids", "0", "NEVER_HIT"])
            .arg(&sample)
            .env(
                "TG_SIDECAR_PYTHON",
                if cfg!(windows) { "python" } else { "python3" },
            )
            .env("TG_SIDECAR_SCRIPT", &mock_no_match);
        if mode == "json" {
            cmd.arg("--json");
        } else if mode == "ndjson" {
            cmd.arg("--ndjson");
        }
        let output = cmd.output().unwrap();
        assert_eq!(
            output.status.code(),
            Some(1),
            "mode={mode} stdout={} stderr={}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let stdout = String::from_utf8_lossy(&output.stdout);
        if mode == "plain" {
            assert!(stdout.trim().is_empty(), "plain stdout={stdout}");
        } else if mode == "json" {
            let v: Value = serde_json::from_str(&stdout).unwrap();
            assert_eq!(v["version"], 1);
            assert_eq!(v["routing_backend"], "GpuSidecar");
            assert_eq!(v["total_matches"], 0);
            assert_eq!(v["gpu_proof"], false);
            assert_eq!(v["fallback_reason"], "torch_regex_cpu_fallback");
        } else {
            let lines: Vec<&str> = stdout.lines().collect();
            assert_eq!(lines.len(), 1, "ndjson stdout={stdout}");
            let summary: Value = serde_json::from_str(lines[0]).unwrap();
            assert_eq!(summary["type"], "summary");
            assert_eq!(summary["total_matches"], 0);
            assert_eq!(summary["gpu_proof"], false);
            assert_eq!(summary["fallback_reason"], "torch_regex_cpu_fallback");
        }
    }
}

#[cfg(not(feature = "cuda"))]
#[test]
fn test_gpu_sidecar_only_matching_json_and_ndjson_preserve_line_total_matches() {
    let dir = tempdir().unwrap();
    let sample = dir.path().join("sample.log");
    fs::write(&sample, "ERR ERR\nERR\nERR\nERR\nERR\n").unwrap();

    let mock_sidecar = dir.path().join("mock_om.py");
    fs::write(
        &mock_sidecar,
        format!(
            r#"import json, os, sys
req = json.loads(sys.stdin.buffer.read())
assert req["payload"]["only_matching"] is True
out = json.dumps({{
    "total_matches": 5,
    "total_files": 1,
    "routing_gpu_device_ids": [0],
    "matches": [
        {{"file": {path:?}, "line_number": 1, "text": "ERR"}},
        {{"file": {path:?}, "line_number": 1, "text": "ERR"}},
        {{"file": {path:?}, "line_number": 2, "text": "ERR"}},
        {{"file": {path:?}, "line_number": 3, "text": "ERR"}},
        {{"file": {path:?}, "line_number": 4, "text": "ERR"}},
        {{"file": {path:?}, "line_number": 5, "text": "ERR"}}
    ]
}}) + "\n"
sys.stdout.write(json.dumps({{"stdout": out, "stderr": "", "exit_code": 0, "pid": os.getpid()}}))
"#,
            path = sample.display().to_string()
        ),
    )
    .unwrap();

    for mode_flag in ["--json", "--ndjson"] {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args([
                "search",
                "--gpu-device-ids",
                "0",
                "--only-matching",
                mode_flag,
                "ERR",
            ])
            .arg(&sample)
            .env(
                "TG_SIDECAR_PYTHON",
                if cfg!(windows) { "python" } else { "python3" },
            )
            .env("TG_SIDECAR_SCRIPT", &mock_sidecar)
            .output()
            .unwrap();

        assert_eq!(output.status.code(), Some(0));
        let stdout = String::from_utf8_lossy(&output.stdout);
        if mode_flag == "--json" {
            let v: Value = serde_json::from_str(&stdout).unwrap();
            assert_eq!(v["total_matches"], 5);
            assert_eq!(v["matches"].as_array().unwrap().len(), 6);
        } else {
            let lines: Vec<&str> = stdout.lines().collect();
            assert_eq!(lines.len(), 7);
            let summary: Value = serde_json::from_str(lines[6]).unwrap();
            assert_eq!(summary["type"], "summary");
            assert_eq!(summary["total_matches"], 5);
        }
    }
}

#[cfg(not(feature = "cuda"))]
#[test]
fn test_gpu_sidecar_invert_only_matching_and_capture_group_json_and_ndjson() {
    let dir = tempdir().unwrap();
    let sample = dir.path().join("sample.py");
    fs::write(
        &sample,
        "keep one\ndrop hit\nall_results.total_matches = 1\n",
    )
    .unwrap();

    let mock_sidecar = dir.path().join("mock_vo_cap.py");
    fs::write(
        &mock_sidecar,
        format!(
            r#"import json, os, sys
req = json.loads(sys.stdin.buffer.read())
payload = req["payload"]
assert payload["only_matching"] is True
if payload["invert_match"]:
    matches = [
        {{"file": {path:?}, "line_number": 1, "text": "keep one"}},
        {{"file": {path:?}, "line_number": 3, "text": "all_results.total_matches = 1"}},
    ]
    total_matches = 2
else:
    assert payload["pattern"] == r"all_results\.(total_matches)"
    matches = [
        {{"file": {path:?}, "line_number": 3, "text": "all_results.total_matches"}},
    ]
    total_matches = 1
out = json.dumps({{
    "total_matches": total_matches,
    "total_files": 1,
    "routing_gpu_device_ids": [0],
    "matches": matches,
}}) + "\n"
sys.stdout.write(json.dumps({{"stdout": out, "stderr": "", "exit_code": 0, "pid": os.getpid()}}))
"#,
            path = sample.display().to_string()
        ),
    )
    .unwrap();

    // -v -o across --json and --ndjson
    for mode_flag in ["--json", "--ndjson"] {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args([
                "search",
                "--gpu-device-ids",
                "0",
                "--invert-match",
                "--only-matching",
                mode_flag,
                "drop",
            ])
            .arg(&sample)
            .env(
                "TG_SIDECAR_PYTHON",
                if cfg!(windows) { "python" } else { "python3" },
            )
            .env("TG_SIDECAR_SCRIPT", &mock_sidecar)
            .output()
            .unwrap();

        assert_eq!(output.status.code(), Some(0));
        let stdout = String::from_utf8_lossy(&output.stdout);
        if mode_flag == "--json" {
            let v: Value = serde_json::from_str(&stdout).unwrap();
            assert_eq!(v["total_matches"], 2);
            assert_eq!(v["matches"][0]["text"], "keep one");
            assert_eq!(v["matches"][1]["text"], "all_results.total_matches = 1");
        } else {
            let lines: Vec<&str> = stdout.lines().collect();
            assert_eq!(lines.len(), 3);
            let m0: Value = serde_json::from_str(lines[0]).unwrap();
            let m1: Value = serde_json::from_str(lines[1]).unwrap();
            let summary: Value = serde_json::from_str(lines[2]).unwrap();
            assert_eq!(m0["text"], "keep one");
            assert_eq!(m1["text"], "all_results.total_matches = 1");
            assert_eq!(summary["type"], "summary");
            assert_eq!(summary["total_matches"], 2);
        }
    }

    // Capture-group regex all_results\.(total_matches) across --json and --ndjson
    for mode_flag in ["--json", "--ndjson"] {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args([
                "search",
                "--gpu-device-ids",
                "0",
                "--only-matching",
                mode_flag,
                r"all_results\.(total_matches)",
            ])
            .arg(&sample)
            .env(
                "TG_SIDECAR_PYTHON",
                if cfg!(windows) { "python" } else { "python3" },
            )
            .env("TG_SIDECAR_SCRIPT", &mock_sidecar)
            .output()
            .unwrap();

        assert_eq!(output.status.code(), Some(0));
        let stdout = String::from_utf8_lossy(&output.stdout);
        if mode_flag == "--json" {
            let v: Value = serde_json::from_str(&stdout).unwrap();
            assert_eq!(v["total_matches"], 1);
            assert_eq!(v["matches"][0]["text"], "all_results.total_matches");
        } else {
            let lines: Vec<&str> = stdout.lines().collect();
            assert_eq!(lines.len(), 2);
            let m0: Value = serde_json::from_str(lines[0]).unwrap();
            let summary: Value = serde_json::from_str(lines[1]).unwrap();
            assert_eq!(m0["text"], "all_results.total_matches");
            assert_eq!(summary["type"], "summary");
            assert_eq!(summary["total_matches"], 1);
        }
    }
}

#[cfg(not(feature = "cuda"))]
#[test]
fn test_gpu_fallback_refusal_names_ignore_scoping_when_rg_is_installed() {
    Command::new("rg")
        .arg("--version")
        .output()
        .expect("BLOCKED_SETUP: real rg must be available on PATH");
    let root = tempdir().unwrap();
    let elsewhere = tempdir().unwrap();
    fs::write(root.path().join(".gitignore"), "*.log\n").unwrap();
    fs::write(root.path().join("a.txt"), "needle\n").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(elsewhere.path())
        .args([
            "search",
            "--gpu-device-ids",
            "0",
            "--max-filesize",
            "1M",
            "needle",
        ])
        .arg(root.path())
        .env_remove("TG_SIDECAR_PYTHON")
        .env_remove("TG_SIDECAR_SCRIPT")
        .env_remove("TG_DISABLE_RG")
        .output()
        .unwrap();

    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(2), "{stderr}");
    assert!(stderr.contains("per-root .gitignore"), "{stderr}");
    assert!(!stderr.contains("Install `rg`"), "{stderr}");
}
