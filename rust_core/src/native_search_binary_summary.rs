use super::{defaulted_scope_fields, NativeSearchConfig, SearchStats, JSON_OUTPUT_VERSION};
use crate::routing::gpu_proof_fields;

pub(super) fn should_emit_ndjson_summary(config: &NativeSearchConfig, stats: &SearchStats) -> bool {
    stats.binary_match_files > 0
        || stats.walk_errors > 0
        || (!config.read_stdin
            && defaulted_scope_fields(
                config.path_was_implicit,
                stats.total_matches.saturating_add(stats.binary_match_files),
            )
            .0
            .is_some())
}

pub(super) fn emit_ndjson_binary_summary(
    config: &NativeSearchConfig,
    stats: &SearchStats,
) -> anyhow::Result<()> {
    let proof_fields = gpu_proof_fields(
        &config.requested_gpu_device_ids,
        config.routing_backend,
        config.sidecar_used,
    );
    let mut summary = serde_json::json!({
        "type": "summary",
        "version": JSON_OUTPUT_VERSION,
        "routing_backend": config.routing_backend,
        "routing_reason": config.routing_reason,
        "sidecar_used": config.sidecar_used,
        "requested_gpu_device_ids": config.requested_gpu_device_ids,
        "routing_gpu_device_ids": [],
        "total_matches": stats.total_matches,
        "binary_match_files": stats.binary_match_files,
    });
    if let Some(value) = proof_fields.gpu_evidence_status {
        summary["gpu_evidence_status"] = value.into();
    }
    if let Some(value) = proof_fields.gpu_proof {
        summary["gpu_proof"] = value.into();
    }
    if let Some(value) = proof_fields.native_gpu_unavailable {
        summary["native_gpu_unavailable"] = value.into();
    }
    if let Some(value) = proof_fields.not_gpu_proof_reason {
        summary["not_gpu_proof_reason"] = value.into();
    }
    if stats.walk_errors > 0 {
        summary["result_incomplete"] = true.into();
        summary["incomplete_reason_class"] = "unreadable_path".into();
        summary["incomplete_paths_count"] = stats.walk_errors.into();
    }
    let (path_was_defaulted, scope_note) = if config.read_stdin {
        (None, None)
    } else {
        defaulted_scope_fields(
            config.path_was_implicit,
            stats.total_matches.saturating_add(stats.binary_match_files),
        )
    };
    if let Some(path_was_defaulted) = path_was_defaulted {
        summary["path_was_defaulted"] = path_was_defaulted.into();
    }
    if let Some(scope_note) = scope_note {
        summary["scope_note"] = scope_note.into();
    }
    let mut output = summary.to_string();
    output.push('\n');
    config.output_target.write_all(output.as_bytes())
}

#[cfg(test)]
mod tests {
    use super::super::NativeOutputTarget;
    use super::*;
    use std::sync::{Arc, Mutex};

    #[test]
    fn should_emit_ndjson_summary_covers_all_trigger_cells() {
        let explicit_cfg = NativeSearchConfig::default();
        let implicit_cfg = NativeSearchConfig {
            path_was_implicit: true,
            ..NativeSearchConfig::default()
        };

        assert!(!should_emit_ndjson_summary(
            &explicit_cfg,
            &SearchStats::default()
        ));
        assert!(!should_emit_ndjson_summary(
            &explicit_cfg,
            &SearchStats {
                total_matches: 3,
                ..SearchStats::default()
            }
        ));
        assert!(should_emit_ndjson_summary(
            &explicit_cfg,
            &SearchStats {
                binary_match_files: 1,
                ..SearchStats::default()
            }
        ));
        assert!(should_emit_ndjson_summary(
            &explicit_cfg,
            &SearchStats {
                walk_errors: 1,
                ..SearchStats::default()
            }
        ));
        assert!(should_emit_ndjson_summary(
            &implicit_cfg,
            &SearchStats::default()
        ));
        assert!(!should_emit_ndjson_summary(
            &implicit_cfg,
            &SearchStats {
                total_matches: 1,
                ..SearchStats::default()
            }
        ));
        assert!(!should_emit_ndjson_summary(
            &implicit_cfg,
            &SearchStats {
                binary_match_files: 0,
                walk_errors: 0,
                total_matches: 2,
                ..SearchStats::default()
            }
        ));
    }

    #[test]
    fn emit_ndjson_binary_summary_serializes_walk_error_without_binary_match() {
        let buffer = Arc::new(Mutex::new(Vec::new()));
        let config = NativeSearchConfig {
            output_target: NativeOutputTarget::Buffer(Arc::clone(&buffer)),
            ..NativeSearchConfig::default()
        };
        let stats = SearchStats {
            total_matches: 2,
            walk_errors: 1,
            binary_match_files: 0,
            ..SearchStats::default()
        };
        assert!(should_emit_ndjson_summary(&config, &stats));

        emit_ndjson_binary_summary(&config, &stats).expect("summary must be written");
        let output = buffer.lock().expect("buffer lock").clone();
        let line = std::str::from_utf8(&output).expect("valid UTF-8");
        assert!(line.ends_with('\n'));
        let summary: serde_json::Value = serde_json::from_str(line.trim_end()).expect("valid JSON");
        assert_eq!(summary["type"], "summary");
        assert_eq!(summary["total_matches"], 2);
        assert_eq!(summary["binary_match_files"], 0);
        assert_eq!(summary["result_incomplete"], true);
        assert_eq!(summary["incomplete_reason_class"], "unreadable_path");
        assert_eq!(summary["incomplete_paths_count"], 1);
        assert!(summary.get("path_was_defaulted").is_none());
        assert!(summary.get("scope_note").is_none());
    }
}
