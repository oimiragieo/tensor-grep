use regex::RegexSetBuilder;
use tensor_grep_rs::crossover::{skip_signal_payload, NoCudaBuildError};
use tensor_grep_rs::gpu_bitparallel::{
    verify_default_bitparallel_parity, BitParallelMatcher, CrossoverCalibrationReport,
    ExecutionBackendKind,
};
use tensor_grep_rs::routing::{gpu_proof_fields, BackendSelection, RoutingDecision};

#[test]
fn gpu_parity_cpu_fallback_never_claims_promotion_proof() {
    let report = CrossoverCalibrationReport::cpu_fallback(true, "CPU fallback only");
    assert_eq!(report.execution_path, ExecutionBackendKind::CpuFallback);
    assert!(!report.native_gpu_executed);
    assert!(!report.promotion_proof);
    assert_eq!(report.crossover_threshold_bytes, None);
    assert!(report.parity_verified);

    // Even with favorable threshold + gpu_beats_cpu=true, CpuFallback must refuse promotion_proof.
    let evaluated = CrossoverCalibrationReport::evaluate(
        ExecutionBackendKind::CpuFallback,
        Some(1_073_741_824),
        true,
        true,
    );
    assert_eq!(evaluated.execution_path, ExecutionBackendKind::CpuFallback);
    assert!(!evaluated.native_gpu_executed);
    assert!(!evaluated.promotion_proof);
    assert_eq!(evaluated.crossover_threshold_bytes, None);

    let live_fallback = CrossoverCalibrationReport::calibrate_cpu_fallback(
        "INFO boot\nERROR critical\nWARN_9 retry\n",
        &["ERROR", "WARN_\\d"],
    )
    .expect("cpu fallback calibration should succeed");
    assert!(live_fallback.parity_verified);
    assert!(!live_fallback.native_gpu_executed);
    assert!(!live_fallback.promotion_proof);
    assert_eq!(live_fallback.crossover_threshold_bytes, None);

    let err = NoCudaBuildError {
        reason: "crossover calibration requires a CUDA-enabled build.".to_string(),
        remediation: "not shipped in this build".to_string(),
    };
    let skip_json = skip_signal_payload(&err);
    assert_eq!(skip_json["calibration_status"], "skipped_no_cuda_build");
    assert_eq!(
        skip_json["bitparallel_calibration"]["promotion_proof"],
        false
    );
    assert_eq!(
        skip_json["bitparallel_calibration"]["native_gpu_executed"],
        false
    );
}

#[test]
fn gpu_parity_routing_proof_fields_enforce_native_and_no_sidecar() {
    let native_decision = RoutingDecision::native_gpu_explicit();
    assert_eq!(native_decision.routing_backend(), "NativeGpuBackend");
    assert!(!native_decision.sidecar_used());

    let native_proof = gpu_proof_fields(
        &[0],
        native_decision.routing_backend(),
        native_decision.sidecar_used(),
    );
    assert_eq!(native_proof.gpu_evidence_status, Some("native"));
    assert_eq!(native_proof.gpu_proof, Some(true));
    assert_eq!(native_proof.native_gpu_unavailable, Some(false));
    assert_eq!(native_proof.not_gpu_proof_reason, None);

    let sidecar_decision = RoutingDecision::gpu_sidecar();
    assert_eq!(sidecar_decision.routing_backend(), "GpuSidecar");
    assert!(sidecar_decision.sidecar_used());
    let sidecar_proof = gpu_proof_fields(
        &[0],
        sidecar_decision.routing_backend(),
        sidecar_decision.sidecar_used(),
    );
    assert_eq!(sidecar_proof.gpu_evidence_status, Some("unsupported"));
    assert_eq!(sidecar_proof.gpu_proof, Some(false));
    assert_eq!(sidecar_proof.native_gpu_unavailable, Some(true));
    assert!(sidecar_proof.not_gpu_proof_reason.is_some());

    let fallback_decision = RoutingDecision::native_cpu_gpu_fallback(true, true);
    let fallback_proof = gpu_proof_fields(
        &[0],
        fallback_decision.routing_backend(),
        fallback_decision.sidecar_used(),
    );
    assert_eq!(fallback_proof.gpu_evidence_status, Some("unsupported"));
    assert_eq!(fallback_proof.gpu_proof, Some(false));
    assert_eq!(fallback_proof.native_gpu_unavailable, Some(true));

    // Even if routing_backend were NativeGpuBackend, sidecar_used=true must still reject proof.
    let forged_sidecar_proof =
        gpu_proof_fields(&[0], BackendSelection::NativeGpu.routing_backend(), true);
    assert_eq!(forged_sidecar_proof.gpu_proof, Some(false));
    assert_eq!(forged_sidecar_proof.native_gpu_unavailable, Some(true));
}

#[test]
fn gpu_parity_bitparallel_scalar_and_regex_parity() {
    let patterns = ["ERROR", "WARN_\\d", "fatal_[a-z][a-z][a-z]", "aa"];
    let corpus = "INFO ok\nERROR disk\nWARN_7 retry\naaa fatal_err\n";
    let matcher = BitParallelMatcher::new(&patterns, false).expect("valid patterns");
    let report = matcher
        .verify_byte_parity(corpus)
        .expect("bitparallel vs scalar parity");
    assert!(report.byte_identical);
    assert!(report.parity_verified);

    let regex_set = RegexSetBuilder::new(patterns).build().expect("valid regex");
    assert_eq!(
        matcher.matching_patterns(corpus),
        regex_set.matches(corpus).into_iter().collect::<Vec<_>>()
    );

    let non_ascii_default = verify_default_bitparallel_parity().expect("default parity");
    assert!(non_ascii_default.byte_identical);
    assert!(!non_ascii_default.parity_verified);
}

#[test]
fn gpu_parity_crossover_promotion_gate_invariants() {
    let no_parity = CrossoverCalibrationReport::evaluate(
        ExecutionBackendKind::NativeGpuKernel,
        Some(1_073_741_824),
        false,
        true,
    );
    assert!(no_parity.native_gpu_executed);
    assert!(!no_parity.promotion_proof);

    let not_faster = CrossoverCalibrationReport::evaluate(
        ExecutionBackendKind::NativeGpuKernel,
        Some(1_073_741_824),
        true,
        false,
    );
    assert!(not_faster.native_gpu_executed);
    assert!(!not_faster.promotion_proof);
    assert_eq!(not_faster.crossover_threshold_bytes, None);

    let missing_threshold = CrossoverCalibrationReport::evaluate(
        ExecutionBackendKind::NativeGpuKernel,
        None,
        true,
        true,
    );
    assert!(missing_threshold.native_gpu_executed);
    assert!(!missing_threshold.promotion_proof);

    let proven = CrossoverCalibrationReport::evaluate(
        ExecutionBackendKind::NativeGpuKernel,
        Some(1_073_741_824),
        true,
        true,
    );
    assert!(proven.native_gpu_executed);
    assert!(proven.promotion_proof);
    assert_eq!(proven.crossover_threshold_bytes, Some(1_073_741_824));
}

#[cfg(feature = "cuda")]
mod cuda_gpu_parity {
    use super::*;
    use serde_json::Value;
    use std::collections::BTreeSet;
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::process::Command;
    use tempfile::tempdir;
    use tensor_grep_rs::gpu_native::{
        enumerate_cuda_devices, gpu_native_search, gpu_native_search_paths,
        gpu_native_search_patterns, GpuNativeSearchConfig, MatchPosition, PatternMatchPosition,
    };

    fn tg() -> Command {
        Command::new(env!("CARGO_BIN_EXE_tg"))
    }

    fn repo_root() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf()
    }

    fn first_device_id() -> i32 {
        let devices = enumerate_cuda_devices().expect("CUDA device enumeration must succeed");
        assert!(!devices.is_empty(), "at least one CUDA device is required");
        devices[0].device_id
    }

    fn cpu_byte_positions(pattern: &str, data: &[u8]) -> Vec<MatchPosition> {
        let needle = pattern.as_bytes();
        if needle.is_empty() || needle.len() > data.len() {
            return Vec::new();
        }
        data.windows(needle.len())
            .enumerate()
            .filter_map(|(offset, window)| {
                (window == needle).then_some(MatchPosition {
                    byte_offset: offset,
                })
            })
            .collect()
    }

    fn cpu_multi_pattern_positions(patterns: &[&str], data: &[u8]) -> Vec<PatternMatchPosition> {
        let mut out = Vec::new();
        for (pattern_id, pattern) in patterns.iter().enumerate() {
            let needle = pattern.as_bytes();
            if needle.is_empty() || needle.len() > data.len() {
                continue;
            }
            for (offset, window) in data.windows(needle.len()).enumerate() {
                if window == needle {
                    out.push(PatternMatchPosition {
                        byte_offset: offset,
                        pattern_id,
                    });
                }
            }
        }
        out.sort();
        out
    }

    type JsonMatchTuple = (String, usize, Option<String>, Option<String>);

    fn extract_json_match_tuples(payload: &Value) -> Vec<JsonMatchTuple> {
        let mut tuples: Vec<JsonMatchTuple> = payload["matches"]
            .as_array()
            .expect("matches array")
            .iter()
            .map(|entry| {
                (
                    entry["file"].as_str().expect("file").to_string(),
                    entry["line"].as_u64().expect("line") as usize,
                    entry
                        .get("text")
                        .and_then(|v| v.as_str())
                        .map(str::to_string),
                    entry
                        .get("bytes")
                        .and_then(|v| v.as_str())
                        .map(str::to_string),
                )
            })
            .collect();
        tuples.sort();
        tuples
    }

    #[test]
    fn gpu_parity_native_gpu_buffer_single_and_multi_pattern_parity() {
        let device_id = first_device_id();
        let buffer = b"INFO boot\nERROR one\n\nWARN two\nERRORWARN combo\n\
                       unicode caf\xc3\xa9 and \xe6\x97\xa5\xe6\x9c\xac\xe8\xaa\x9e\n\
                       overlapping aaaa\n";

        let gpu_single = gpu_native_search("ERROR", buffer, device_id)
            .expect("native CUDA single-pattern search must succeed");
        assert_eq!(gpu_single, cpu_byte_positions("ERROR", buffer));

        let gpu_overlap = gpu_native_search("aa", buffer, device_id)
            .expect("native CUDA overlapping search must succeed");
        assert_eq!(gpu_overlap, cpu_byte_positions("aa", buffer));

        let patterns = ["ERROR", "WARN", "caf\u{00e9}", "\u{65e5}\u{672c}\u{8a9e}"];
        let gpu_multi = gpu_native_search_patterns(&patterns, buffer, device_id)
            .expect("native CUDA multi-pattern search must succeed");
        assert_eq!(gpu_multi, cpu_multi_pattern_positions(&patterns, buffer));
    }

    #[test]
    fn gpu_parity_native_gpu_backend_search_json_and_sidecar_false() {
        let dir = tempdir().unwrap();
        let corpus = dir.path().join("corpus");
        fs::create_dir(&corpus).unwrap();
        fs::write(corpus.join("a.log"), "INFO boot\n\nERROR alpha\n").unwrap();
        fs::write(
            corpus.join("crlf.log"),
            b"INFO crlf\r\nERROR crlf line\r\nWARN tail\r\n",
        )
        .unwrap();
        fs::write(
            corpus.join("invalid_utf8.log"),
            b"INFO ok\nbad\xffERROR bytes\n",
        )
        .unwrap();
        fs::write(corpus.join("boundary_a.txt"), "prefix ERR").unwrap();
        fs::write(corpus.join("boundary_b.txt"), "OR split should not match\n").unwrap();

        let gpu_out = tg()
            .current_dir(repo_root())
            .arg("search")
            .arg("--fixed-strings")
            .arg("--gpu-device-ids")
            .arg("0")
            .arg("--json")
            .arg("ERROR")
            .arg(&corpus)
            .output()
            .unwrap();
        assert!(
            gpu_out.status.success(),
            "gpu search failed: stderr={}",
            String::from_utf8_lossy(&gpu_out.stderr)
        );

        let cpu_out = tg()
            .current_dir(repo_root())
            .arg("search")
            .arg("--fixed-strings")
            .arg("--cpu")
            .arg("--json")
            .arg("ERROR")
            .arg(&corpus)
            .output()
            .unwrap();
        assert!(
            cpu_out.status.success(),
            "cpu search failed: stderr={}",
            String::from_utf8_lossy(&cpu_out.stderr)
        );

        let gpu_json: Value = serde_json::from_slice(&gpu_out.stdout).expect("valid gpu json");
        let cpu_json: Value = serde_json::from_slice(&cpu_out.stdout).expect("valid cpu json");

        assert_eq!(gpu_json["routing_backend"], "NativeGpuBackend");
        assert_eq!(gpu_json["sidecar_used"], false);
        assert_eq!(gpu_json["gpu_proof"], true);
        assert_eq!(gpu_json["native_gpu_unavailable"], false);
        assert_eq!(gpu_json["total_matches"], 3);
        assert_eq!(cpu_json["total_matches"], 3);
        assert_eq!(
            extract_json_match_tuples(&gpu_json),
            extract_json_match_tuples(&cpu_json)
        );
    }

    #[test]
    fn gpu_parity_native_gpu_search_paths_multi_pattern_and_calibration_report() {
        let device_id = first_device_id();
        let dir = tempdir().unwrap();
        let corpus = dir.path().join("multi");
        fs::create_dir(&corpus).unwrap();
        let mut content = String::new();
        for i in 0..2000 {
            content.push_str(&format!(
                "INFO row {i}\nERROR fail {i}\nWARN retry {i}\nFATAL stop {i}\n"
            ));
        }
        let log_path = corpus.join("events.log");
        fs::write(&log_path, &content).unwrap();

        let config = GpuNativeSearchConfig {
            patterns: vec![
                "ERROR fail".to_string(),
                "WARN retry".to_string(),
                "FATAL stop".to_string(),
            ],
            paths: vec![log_path],
            no_ignore: true,
            glob: Vec::new(),
            hidden: false,
            max_depth: None,
            max_batch_bytes: None,
            path_was_implicit: false,
        };
        let stats = gpu_native_search_paths(&config, device_id)
            .expect("gpu_native_search_paths must succeed");
        assert_eq!(stats.total_matches, 6000);
        assert_eq!(stats.selected_device.device_id, device_id);

        let line_set: BTreeSet<(usize, usize, Vec<u8>)> = stats
            .matches
            .into_iter()
            .map(|m| (m.line_number, m.pattern_id, m.raw))
            .collect();
        assert_eq!(line_set.len(), 6000);

        // Verify CrossoverCalibrationReport evaluation invariants with real native GPU execution.
        let report_no_speedup = CrossoverCalibrationReport::evaluate(
            ExecutionBackendKind::NativeGpuKernel,
            Some(content.len() as u64),
            true,
            false,
        );
        assert!(report_no_speedup.native_gpu_executed);
        assert!(!report_no_speedup.promotion_proof);
    }
}
