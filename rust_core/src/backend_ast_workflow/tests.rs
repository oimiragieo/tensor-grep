#![allow(unused_imports)]
use super::*;

#[allow(clippy::module_inception)]
#[cfg(test)]
mod tests {
    // M16 audit: Rust `tg scan` (handle_ast_scan, config route) DROPPED composite
    // rules (`rule: { any: [...] }` and `pattern:` LIST shapes) and custom
    // severity/message. Pre-fix, `parse_rule_item` (`:879`) early-returns None
    // via `extract_rule_pattern(item)?` whenever the item has no flat string
    // `pattern`/`rule.pattern` (`:1074-1087`), and `AstRuleSpec` carried only
    // `{id, pattern, language}` so severity/message could not survive discovery.
    // The Python project-scan twin (`cli/ast_workflows.py:_load_rule_specs_and_meta`)
    // already threads severity/message into rule specs and findings; the Rust
    // route is the gap this module closes. CI is the compile/test oracle; the
    // structural RED arguments are recorded per test so a regression is
    // attributable without a local compile.
    use super::*;
    use tempfile::tempdir;

    fn orchestrator_for_tests() -> AstWorkflowOrchestrator {
        AstWorkflowOrchestrator {
            root_dir: PathBuf::from("."),
            config_path: PathBuf::from("sgconfig.yml"),
        }
    }

    fn config_for_tests() -> AstProjectConfig {
        AstProjectConfig {
            rule_dirs: vec!["rules".to_string()],
            test_dirs: vec!["tests".to_string()],
            language: "python".to_string(),
        }
    }

    /// RED (pre-fix): `extract_rule_pattern` only reads flat string
    /// `pattern` / `rule.pattern`, so a `rule: { any: [...] }` item yields None
    /// at `parse_rule_item:879` and the rule is DROPPED (`discover_rules` skips
    /// None entries). GREEN (post-fix): `extract_rule_member_patterns` reads the
    /// `any:` sequence, so one spec is produced whose `pattern` is the FIRST
    /// member and whose `patterns` carries ALL members.
    #[test]
    fn composite_any_rule_parses_with_all_members_kept() {
        let item: serde_yaml::Value = serde_yaml::from_str(
            "id: no-print\n\
             language: python\n\
             severity: high\n\
             message: Avoid print calls.\n\
             rule:\n\
             \x20 any:\n\
             \x20   - pattern: print($A)\n\
             \x20   - pattern: println($A)\n",
        )
        .unwrap();
        let payload = item.clone();
        let spec = orchestrator_for_tests()
            .parse_rule_item(
                &item,
                &payload,
                &config_for_tests(),
                Path::new("no-print.yml"),
                Some(0),
            )
            .unwrap()
            .expect("composite any-of rule must be parsed, not dropped");
        assert_eq!(spec.id, "no-print");
        assert_eq!(spec.pattern, "print($A)");
        assert_eq!(spec.patterns, vec!["print($A)", "println($A)"]);
        assert_eq!(spec.language, "python");
    }

    /// RED (pre-fix): a `pattern:` LIST has no `as_str`, so
    /// `extract_rule_pattern` returns None and the rule is dropped.
    /// GREEN (post-fix): the sequence is collected into member patterns.
    #[test]
    fn pattern_list_rule_parses_with_all_members_kept() {
        let item: serde_yaml::Value = serde_yaml::from_str(
            "id: multi-pattern\n\
             language: python\n\
             pattern:\n\
             \x20 - alpha(x)\n\
             \x20 - beta(x)\n",
        )
        .unwrap();
        let payload = item.clone();
        let spec = orchestrator_for_tests()
            .parse_rule_item(
                &item,
                &payload,
                &config_for_tests(),
                Path::new("multi-pattern.yml"),
                Some(0),
            )
            .unwrap()
            .expect("pattern-list rule must be parsed, not dropped");
        assert_eq!(spec.id, "multi-pattern");
        assert_eq!(spec.pattern, "alpha(x)");
        assert_eq!(spec.patterns, vec!["alpha(x)", "beta(x)"]);
        assert_eq!(spec.language, "python");
    }

    /// RED (pre-fix): `AstRuleSpec` has no `severity`/`message` fields, so this
    /// test does not COMPILE against the pre-fix struct — the fields (and thus
    /// the drop of the metadata) are the defect. GREEN (post-fix): the custom
    /// severity/message from the rule item round-trip into the emitted spec.
    #[test]
    fn custom_severity_and_message_survive_rule_parsing() {
        let item: serde_yaml::Value = serde_yaml::from_str(
            "id: sev-msg\n\
             language: python\n\
             severity: error\n\
             message: Custom message text.\n\
             pattern: danger(x)\n",
        )
        .unwrap();
        let payload = item.clone();
        let spec = orchestrator_for_tests()
            .parse_rule_item(
                &item,
                &payload,
                &config_for_tests(),
                Path::new("sev-msg.yml"),
                Some(0),
            )
            .unwrap()
            .expect("rule with severity/message must be parsed");
        assert_eq!(spec.severity, "error");
        assert_eq!(spec.message, "Custom message text.");
    }

    /// Mirrors the Python twin `_load_rule_specs_and_meta`
    /// (`cli/ast_workflows.py:328-329`): severity/message fall back item ->
    /// payload -> default ("warning" / ""). RED (pre-fix) at compile time (fields
    /// absent); GREEN (post-fix) with identical fallback order.
    #[test]
    fn severity_and_message_fall_back_to_payload_then_defaults() {
        let payload: serde_yaml::Value = serde_yaml::from_str(
            "id: top\n\
             language: python\n\
             severity: critical\n\
             message: Payload message.\n\
             rules:\n\
             \x20 - pattern: toprule(x)\n",
        )
        .unwrap();
        let item = payload.get("rules").unwrap().get(0).unwrap().clone();

        let spec = orchestrator_for_tests()
            .parse_rule_item(
                &item,
                &payload,
                &config_for_tests(),
                Path::new("top.yml"),
                None,
            )
            .unwrap()
            .expect("payload-level metadata must apply to bare rule items");
        assert_eq!(spec.severity, "critical");
        assert_eq!(spec.message, "Payload message.");

        let bare: serde_yaml::Value = serde_yaml::from_str(
            "id: no-meta\n\
             language: python\n\
             pattern: plain(x)\n",
        )
        .unwrap();
        let bare_payload = bare.clone();
        let defaulted = orchestrator_for_tests()
            .parse_rule_item(
                &bare,
                &bare_payload,
                &config_for_tests(),
                Path::new("no-meta.yml"),
                None,
            )
            .unwrap()
            .expect("metadata-less rule must still parse");
        assert_eq!(defaulted.severity, "warning");
        assert_eq!(defaulted.message, "");
    }

    /// Fail-closed scope pin for M16: an `all:`-only composite body needs
    /// same-node intersection semantics the native per-pattern matcher cannot
    /// express, so it MUST stay dropped (None) on both pre- and post-fix code.
    /// This is a behavior pin, not a red-green arm: it passes in BOTH arms and
    /// exists to prevent a future half-implementation that would under-match.
    #[test]
    fn all_only_composite_rule_stays_dropped_fail_closed() {
        let item: serde_yaml::Value = serde_yaml::from_str(
            "id: all-only\n\
             language: python\n\
             rule:\n\
             \x20 all:\n\
             \x20   - pattern: a(x)\n\
             \x20   - pattern: b(x)\n",
        )
        .unwrap();
        let payload = item.clone();
        assert!(
            orchestrator_for_tests()
                .parse_rule_item(
                    &item,
                    &payload,
                    &config_for_tests(),
                    Path::new("all-only.yml"),
                    Some(0),
                )
                .unwrap()
                .is_none(),
            "all:-only composite rules must be dropped, never under-matched"
        );
    }

    /// Cache-compatibility pin: `ProjectDataV6` is persisted to
    /// `.tg_cache/ast/project_data_v6.json`; a cache written by a pre-M16 build
    /// serializes `AstRuleSpec` WITHOUT the new fields, so the new fields must
    /// carry `serde(default)` and deserialize to the defaults. RED (pre-fix) at
    /// compile time (fields absent); GREEN (post-fix) with the defaults.
    #[test]
    fn stale_cache_rule_spec_json_without_new_fields_deserializes_with_defaults() {
        let json = r#"{"id":"r1","pattern":"foo(x)","language":"python"}"#;
        let spec: AstRuleSpec = serde_json::from_str(json).unwrap();
        assert_eq!(spec.patterns, Vec::<String>::new());
        assert_eq!(spec.severity, "warning");
        assert_eq!(spec.message, "");
        assert_eq!(spec.pattern, "foo(x)");
    }

    /// End-to-end union counting: a composite rule (two member patterns) must
    /// match when EITHER member matches, count distinct files once, and sum
    /// member matches — proven through the REAL AstBackend (tree-sitter) over a
    /// temp fixture, so no rg/ast-grep binary is involved. RED (pre-fix) at
    /// compile time: `AstRuleSpec` had no `patterns` field and there was no
    /// member-union path in `execute_ast_scan_core` (it consumed only
    /// `rule.pattern`, `:236/:242`). GREEN (post-fix): members are unioned.
    #[test]
    fn scan_core_counts_composite_rule_as_union_across_members() {
        let dir = tempdir().unwrap();
        let file_path = dir.path().join("sample.py");
        fs::write(
            &file_path,
            "alpha_result = alpha(1)\nbeta_result = beta(2)\n",
        )
        .unwrap();

        let orchestrator = AstWorkflowOrchestrator {
            root_dir: dir.path().to_path_buf(),
            config_path: dir.path().join("sgconfig.yml"),
        };
        let rule_spec = AstRuleSpec {
            id: "composite".to_string(),
            pattern: "alpha".to_string(),
            patterns: vec!["alpha".to_string(), "beta".to_string()],
            severity: "high".to_string(),
            message: "avoid alpha and beta".to_string(),
            language: "python".to_string(),
        };
        let data = ProjectDataV6 {
            project_cfg: serde_json::json!({}),
            rule_specs: vec![rule_spec.clone()],
            candidate_files: vec![file_path.to_string_lossy().into_owned()],
            test_data: Vec::new(),
            orchestration_hints: orchestrator.precompute_orchestration_hints(&[rule_spec]),
            validation_metadata: ValidationMetadata {
                rule_files: HashMap::new(),
                test_files: HashMap::new(),
                tree_dirs: HashMap::new(),
                rule_file_sha256: HashMap::new(),
                test_file_sha256: HashMap::new(),
            },
            cache_schema_version: PROJECT_DATA_V6_SCHEMA_VERSION,
            config_path: String::new(),
            config_sha256: String::new(),
        };
        let mut lang_to_files: HashMap<String, Vec<PathBuf>> = HashMap::new();
        lang_to_files.insert("python".to_string(), vec![file_path]);

        let backend = AstBackend::new();
        let mut output = Vec::new();
        let success =
            execute_ast_scan_core(&orchestrator, &data, &backend, &lang_to_files, &mut output)
                .unwrap();
        assert!(success);
        let stdout = String::from_utf8(output).unwrap();
        assert!(
            stdout.contains("[scan] rule=composite lang=python matches=2 files=1"),
            "unexpected scan line in: {stdout}"
        );
        assert!(
            stdout.contains("Scan completed. rules=1 matched_rules=1 total_matches=2"),
            "unexpected summary in: {stdout}"
        );
    }

    /// F1 RED (pre-fix of THIS commit): the round-1 union deduplicated by
    /// (file, line), so `alpha(1); alpha(2)` with members `alpha` + `alpha(1)`
    /// counted 1 — but whole-config ast-grep counts 3 (two DISTINCT identifier
    /// nodes and one call node all on the same line; measured against real
    /// ast-grep by the codex gate). GREEN (post-fix): the union identity is the
    /// AST SPAN (file, start_byte, end_byte) — each node counts once; only the
    /// SAME node matched by several members deduplicates. A single-pattern rule
    /// keeps the legacy per-node count (2), and a duplicate-member composite
    /// (same span twice) counts 1, not 2.
    #[test]
    fn scan_core_counts_composite_span_union_and_keeps_single_pattern_node_counts() {
        let dir = tempdir().unwrap();
        let file_path = dir.path().join("sample.py");
        // One line: two `alpha` identifier nodes (at bytes [0,5) and [9,14))
        // and one `alpha(1)` call node ([0,8)) — three distinct AST spans.
        fs::write(&file_path, "alpha(1); alpha(2)\n").unwrap();

        let orchestrator = AstWorkflowOrchestrator {
            root_dir: dir.path().to_path_buf(),
            config_path: dir.path().join("sgconfig.yml"),
        };
        let single = AstRuleSpec {
            id: "single".to_string(),
            pattern: "alpha".to_string(),
            patterns: Vec::new(),
            severity: "warning".to_string(),
            message: String::new(),
            language: "python".to_string(),
        };
        let composite = AstRuleSpec {
            id: "composite".to_string(),
            pattern: "alpha".to_string(),
            patterns: vec!["alpha".to_string(), "alpha(1)".to_string()],
            severity: "high".to_string(),
            message: String::new(),
            language: "python".to_string(),
        };
        let duplicate_member = AstRuleSpec {
            id: "duplicate-member".to_string(),
            pattern: "alpha(1)".to_string(),
            patterns: vec!["alpha(1)".to_string(), "alpha(1)".to_string()],
            severity: "medium".to_string(),
            message: String::new(),
            language: "python".to_string(),
        };
        let data = ProjectDataV6 {
            project_cfg: serde_json::json!({}),
            rule_specs: vec![single.clone(), composite.clone(), duplicate_member.clone()],
            candidate_files: vec![file_path.to_string_lossy().into_owned()],
            test_data: Vec::new(),
            orchestration_hints: orchestrator.precompute_orchestration_hints(&[
                single,
                composite.clone(),
                duplicate_member,
            ]),
            validation_metadata: ValidationMetadata {
                rule_files: HashMap::new(),
                test_files: HashMap::new(),
                tree_dirs: HashMap::new(),
                rule_file_sha256: HashMap::new(),
                test_file_sha256: HashMap::new(),
            },
            cache_schema_version: PROJECT_DATA_V6_SCHEMA_VERSION,
            config_path: String::new(),
            config_sha256: String::new(),
        };
        let mut lang_to_files: HashMap<String, Vec<PathBuf>> = HashMap::new();
        lang_to_files.insert("python".to_string(), vec![file_path]);

        let backend = AstBackend::new();
        let mut output = Vec::new();
        execute_ast_scan_core(&orchestrator, &data, &backend, &lang_to_files, &mut output).unwrap();
        let stdout = String::from_utf8(output).unwrap();
        assert!(
            stdout.contains("[scan] rule=single lang=python matches=2 files=1"),
            "single-pattern per-node count must be preserved: {stdout}"
        );
        assert!(
            stdout.contains("[scan] rule=composite lang=python matches=3 files=1"),
            "composite must count each distinct AST span (2 identifiers + 1 call): {stdout}"
        );
        assert!(
            stdout.contains("[scan] rule=duplicate-member lang=python matches=1 files=1"),
            "the same node matched by two members must count once: {stdout}"
        );
        assert!(
            stdout.contains("Scan completed. rules=3 matched_rules=3 total_matches=6"),
            "unexpected summary in: {stdout}"
        );
    }

    /// F3 RED (pre-fix of THIS commit): a pre-M16 cache (no `cache_schema_version`,
    /// specs without severity/message) deserialized via serde defaults and was
    /// SERVED on mtime freshness, keeping stale rule truths forever. GREEN
    /// (post-fix): `load_cache` rejects the legacy discriminator and returns
    /// None so `load_project_data` rebuilds from source YAML.
    #[test]
    fn load_cache_rejects_legacy_schema_cache() {
        let dir = tempdir().unwrap();
        let config_path = dir.path().join("sgconfig.yml");
        fs::write(&config_path, "language: python\n").unwrap();
        let orchestrator = AstWorkflowOrchestrator {
            root_dir: dir.path().to_path_buf(),
            config_path,
        };
        let cache_file = orchestrator.get_cache_file();
        fs::create_dir_all(cache_file.parent().unwrap()).unwrap();
        fs::write(
            &cache_file,
            r#"{"project_cfg":{},"rule_specs":[{"id":"r1","pattern":"foo(x)","language":"python"}],"candidate_files":[],"test_data":[],"orchestration_hints":{},"validation_metadata":{"rule_files":{},"test_files":{},"tree_dirs":{}}}"#,
        )
        .unwrap();
        assert!(
            orchestrator.load_cache().unwrap().is_none(),
            "legacy-schema cache must be rejected and rebuilt from source"
        );
    }

    /// F3 pin: a CURRENT-schema cache (with the discriminator) is still served
    /// on mtime freshness, carrying composite members and severity/message.
    #[test]
    fn load_cache_accepts_current_schema_cache() {
        let dir = tempdir().unwrap();
        let config_path = dir.path().join("sgconfig.yml");
        fs::write(&config_path, "language: python\n").unwrap();
        let orchestrator = AstWorkflowOrchestrator {
            root_dir: dir.path().to_path_buf(),
            config_path,
        };
        let (current_cfg, canonical_config_path, config_sha256) =
            orchestrator.load_config_with_identity().unwrap();
        let data = ProjectDataV6 {
            project_cfg: serde_json::to_value(&current_cfg).unwrap(),
            rule_specs: vec![AstRuleSpec {
                id: "r1".to_string(),
                pattern: "foo(x)".to_string(),
                patterns: vec!["foo(x)".to_string(), "bar(x)".to_string()],
                severity: "high".to_string(),
                message: "custom message".to_string(),
                language: "python".to_string(),
            }],
            candidate_files: Vec::new(),
            test_data: Vec::new(),
            orchestration_hints: serde_json::json!({}),
            validation_metadata: ValidationMetadata {
                rule_files: HashMap::new(),
                test_files: HashMap::new(),
                tree_dirs: HashMap::new(),
                rule_file_sha256: HashMap::new(),
                test_file_sha256: HashMap::new(),
            },
            cache_schema_version: PROJECT_DATA_V6_SCHEMA_VERSION,
            config_path: canonical_config_path,
            config_sha256,
        };
        let cache_file = orchestrator.get_cache_file();
        assert_eq!(
            cache_file.file_name().and_then(|s| s.to_str()),
            Some("project_data_v6.json")
        );
        fs::create_dir_all(cache_file.parent().unwrap()).unwrap();
        // Raw unauthenticated JSON must be rejected as a cache miss.
        fs::write(&cache_file, serde_json::to_string(&data).unwrap()).unwrap();
        assert!(orchestrator.load_cache().unwrap().is_none());

        orchestrator.save_cache(&data).unwrap();
        let loaded = orchestrator
            .load_cache()
            .unwrap()
            .expect("authenticated current-schema cache must be served");
        assert_eq!(loaded.rule_specs[0].patterns.len(), 2);
        assert_eq!(loaded.rule_specs[0].severity, "high");
        assert_eq!(loaded.rule_specs[0].message, "custom message");

        // Same-mtime in-place edit of sgconfig.yml must be rejected by config_sha256 / project_cfg.
        let orig_mtime = fs::metadata(&orchestrator.config_path)
            .unwrap()
            .modified()
            .unwrap();
        fs::write(&orchestrator.config_path, "language: rust\n").unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&orchestrator.config_path)
            .unwrap()
            .set_modified(orig_mtime)
            .unwrap();
        assert!(
            orchestrator.load_cache().unwrap().is_none(),
            "same-mtime edit to sgconfig.yml must invalidate cache"
        );
    }

    /// F4 RED (pre-fix of THIS commit): `as_str()` discarded truthy non-string
    /// scalars, so `severity: 5` / `severity: true` fell back to "warning"
    /// while Python's `str(...)` produced "5" / "True". GREEN (post-fix): the
    /// conversion mirrors Python's truthiness + str().
    #[test]
    fn severity_message_accept_truthy_nonstring_scalars_like_python() {
        let orch = orchestrator_for_tests();
        let cfg = config_for_tests();

        let int_item: serde_yaml::Value = serde_yaml::from_str(
            "id: nummeta\n\
             language: python\n\
             severity: 5\n\
             pattern: danger(x)\n",
        )
        .unwrap();
        let int_payload = int_item.clone();
        let spec = orch
            .parse_rule_item(
                &int_item,
                &int_payload,
                &cfg,
                Path::new("nummeta.yml"),
                None,
            )
            .unwrap()
            .expect("numeric severity must parse");
        assert_eq!(spec.severity, "5");

        let bool_item: serde_yaml::Value = serde_yaml::from_str(
            "id: boolmeta\n\
             language: python\n\
             severity: true\n\
             pattern: danger(x)\n",
        )
        .unwrap();
        let bool_payload = bool_item.clone();
        let spec = orch
            .parse_rule_item(
                &bool_item,
                &bool_payload,
                &cfg,
                Path::new("boolmeta.yml"),
                None,
            )
            .unwrap()
            .expect("boolean severity must parse");
        assert_eq!(spec.severity, "True");

        let falsy_item: serde_yaml::Value = serde_yaml::from_str(
            "id: falsymeta\n\
             language: python\n\
             severity: 0\n\
             message: 7\n\
             pattern: danger(x)\n",
        )
        .unwrap();
        let falsy_payload = falsy_item.clone();
        let spec = orch
            .parse_rule_item(
                &falsy_item,
                &falsy_payload,
                &cfg,
                Path::new("falsymeta.yml"),
                None,
            )
            .unwrap()
            .expect("falsy metadata must still parse");
        assert_eq!(spec.severity, "warning");
        assert_eq!(spec.message, "7");
    }

    /// F3 RED (pre-fix of THIS commit): serde_yaml's `Number` display emits
    /// `.nan` / `.inf` / `-.inf` while Python's `str(float)` emits `nan` /
    /// `inf` / `-inf`. GREEN (post-fix): non-finite floats are special-cased to
    /// the Python spellings (all truthy, so they pass through like Python).
    #[test]
    fn nonfinite_float_metadata_uses_python_spellings() {
        let orch = orchestrator_for_tests();
        let cfg = config_for_tests();

        for (yaml_scalar, expected) in [(".nan", "nan"), (".inf", "inf"), ("-.inf", "-inf")] {
            let item: serde_yaml::Value = serde_yaml::from_str(&format!(
                "id: floatmeta\n\
                 language: python\n\
                 severity: {yaml_scalar}\n\
                 pattern: danger(x)\n"
            ))
            .unwrap();
            let payload = item.clone();
            let spec = orch
                .parse_rule_item(&item, &payload, &cfg, Path::new("floatmeta.yml"), None)
                .unwrap()
                .expect("non-finite float severity must parse");
            assert_eq!(spec.severity, expected);
        }
    }

    fn orchestrator_at(root: &Path) -> AstWorkflowOrchestrator {
        AstWorkflowOrchestrator {
            root_dir: root.to_path_buf(),
            config_path: root.join("sgconfig.yml"),
        }
    }

    #[test]
    fn configured_rule_and_test_dirs_reject_escape_paths() {
        let root = tempdir().unwrap();
        let outside = tempdir().unwrap();
        fs::write(root.path().join("sgconfig.yml"), "language: python\n").unwrap();
        let orchestrator = orchestrator_at(root.path());

        for hostile in [
            "../outside".to_string(),
            outside.path().to_string_lossy().into_owned(),
        ] {
            let rules = AstProjectConfig {
                rule_dirs: vec![hostile.clone()],
                test_dirs: Vec::new(),
                language: "python".into(),
            };
            assert!(orchestrator.discover_rules(&rules).is_err(), "{hostile}");

            let tests = AstProjectConfig {
                rule_dirs: Vec::new(),
                test_dirs: vec![hostile.clone()],
                language: "python".into(),
            };
            assert!(orchestrator.discover_tests(&tests).is_err(), "{hostile}");
        }
    }

    fn empty_project_data() -> ProjectDataV6 {
        ProjectDataV6 {
            project_cfg: serde_json::json!({}),
            rule_specs: Vec::new(),
            candidate_files: Vec::new(),
            test_data: Vec::new(),
            orchestration_hints: serde_json::json!({}),
            validation_metadata: ValidationMetadata {
                rule_files: HashMap::new(),
                test_files: HashMap::new(),
                tree_dirs: HashMap::new(),
                rule_file_sha256: HashMap::new(),
                test_file_sha256: HashMap::new(),
            },
            cache_schema_version: PROJECT_DATA_V6_SCHEMA_VERSION,
            config_path: String::new(),
            config_sha256: String::new(),
        }
    }

    #[test]
    fn save_cache_refuses_preplanted_leaf_symlink() {
        let root = tempdir().unwrap();
        fs::write(root.path().join("sgconfig.yml"), "language: python\n").unwrap();
        let cache_dir = root.path().join(".tg_cache").join("ast");
        fs::create_dir_all(&cache_dir).unwrap();
        let outside = root.path().join("outside.json");
        fs::write(&outside, b"preserve me").unwrap();
        let cache_file = cache_dir.join("project_data_v6.json");

        #[cfg(unix)]
        std::os::unix::fs::symlink(&outside, &cache_file).unwrap();
        #[cfg(windows)]
        if let Err(err) = std::os::windows::fs::symlink_file(&outside, &cache_file) {
            if err.raw_os_error() == Some(1314) {
                return;
            }
            panic!("failed to create test symlink: {err}");
        }

        assert!(orchestrator_at(root.path())
            .save_cache(&empty_project_data())
            .is_err());
        assert_eq!(fs::read(&outside).unwrap(), b"preserve me");
    }

    #[test]
    fn default_config_refuses_out_of_root_symlink() {
        let root = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let outside_config = outside.path().join("sgconfig.yml");
        fs::write(&outside_config, "language: python\n").unwrap();
        let default_config = root.path().join("sgconfig.yml");

        #[cfg(unix)]
        std::os::unix::fs::symlink(&outside_config, &default_config).unwrap();
        #[cfg(windows)]
        if let Err(err) = std::os::windows::fs::symlink_file(&outside_config, &default_config) {
            if err.raw_os_error() == Some(1314) {
                return;
            }
            panic!("failed to create test symlink: {err}");
        }

        let error = AstWorkflowOrchestrator::new_from(None, root.path())
            .err()
            .expect("out-of-root default config symlink must be refused");
        assert!(error.to_string().contains("not a regular file"));
    }

    #[test]
    fn load_cache_refuses_symlink_leaf_and_out_of_root_cached_paths() {
        let root = tempdir().unwrap();
        let outside = tempdir().unwrap();
        fs::write(root.path().join("sgconfig.yml"), "language: python\n").unwrap();
        let orchestrator = orchestrator_at(root.path());
        let cache_file = orchestrator.get_cache_file();
        fs::create_dir_all(cache_file.parent().unwrap()).unwrap();
        let outside_cache = outside.path().join("cache.json");
        fs::write(
            &outside_cache,
            serde_json::to_vec(&empty_project_data()).unwrap(),
        )
        .unwrap();

        #[cfg(unix)]
        std::os::unix::fs::symlink(&outside_cache, &cache_file).unwrap();
        #[cfg(windows)]
        if let Err(err) = std::os::windows::fs::symlink_file(&outside_cache, &cache_file) {
            if err.raw_os_error() == Some(1314) {
                return;
            }
            panic!("failed to create test symlink: {err}");
        }
        assert!(orchestrator.load_cache().unwrap().is_none());
        fs::remove_file(&cache_file).unwrap();

        let outside_candidate = outside.path().join("outside.py");
        fs::write(&outside_candidate, "danger()\n").unwrap();
        let mut candidate_escape = empty_project_data();
        candidate_escape.candidate_files = vec![outside_candidate.to_string_lossy().into_owned()];
        fs::write(&cache_file, serde_json::to_vec(&candidate_escape).unwrap()).unwrap();
        assert!(orchestrator.load_cache().unwrap().is_none());

        let outside_rule = outside.path().join("outside-rule.yml");
        fs::write(&outside_rule, "id: outside\npattern: danger\n").unwrap();
        let rule_mtime = fs::metadata(&outside_rule)
            .unwrap()
            .modified()
            .unwrap()
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap()
            .as_nanos() as u64;
        let mut rule_escape = empty_project_data();
        rule_escape
            .validation_metadata
            .rule_files
            .insert(outside_rule.to_string_lossy().into_owned(), rule_mtime);
        fs::write(&cache_file, serde_json::to_vec(&rule_escape).unwrap()).unwrap();
        assert!(orchestrator.load_cache().unwrap().is_none());
    }

    #[cfg(unix)]
    #[test]
    fn worker_endpoint_metadata_is_owner_only() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempdir().unwrap();
        let canonical_root = fs::canonicalize(root.path()).unwrap();
        let target = publish_worker_endpoint_metadata(&canonical_root, b"secret metadata").unwrap();
        let mode = target.metadata().unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        target.remove_file().unwrap();
    }

    #[test]
    fn worker_frame_deadline_is_cumulative_across_slow_reads() {
        use std::io::Write;
        use std::net::{TcpListener, TcpStream};
        use std::time::{Duration, Instant};

        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let address = listener.local_addr().unwrap();
        let mut client = TcpStream::connect(address).unwrap();
        let (mut server, _) = listener.accept().unwrap();
        let sender = std::thread::spawn(move || {
            for _ in 0..10 {
                if client.write_all(b"{").is_err() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(20));
            }
        });

        let started = Instant::now();
        let error = read_worker_request_frame(&mut server, Duration::from_millis(75)).unwrap_err();
        assert!(started.elapsed() < Duration::from_millis(500));
        assert!(matches!(
            error.kind(),
            std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock
        ));
        drop(server);
        sender.join().unwrap();
    }

    fn invoke_worker(root: &Path, token: &str, request: &[u8]) -> (bool, SessionResponse, String) {
        use std::io::{BufRead, BufReader, Read, Write};
        use std::net::{Shutdown, TcpListener, TcpStream};

        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let address = listener.local_addr().unwrap();
        let mut client = TcpStream::connect(address).unwrap();
        let (mut server, _) = listener.accept().unwrap();
        client.write_all(request).unwrap();
        client.shutdown(Shutdown::Write).unwrap();

        let mut worker = ResidentAstWorker::new();
        let stopped = handle_worker_connection(&mut server, root, token, &mut worker).unwrap();
        drop(server);
        let mut reader = BufReader::new(client);
        let mut header = String::new();
        reader.read_line(&mut header).unwrap();
        let trimmed = header.trim();
        let success = trimmed.contains("\"success\":true");
        let error = trimmed
            .split("\"error\":\"")
            .nth(1)
            .and_then(|rest| rest.split('"').next())
            .map(ToString::to_string);
        let response = SessionResponse {
            success,
            version: None,
            error,
            body_len: None,
            oversized_files: None,
            oversized_warning: None,
            utf16_warning: None,
        };
        let mut output = String::new();
        if let Err(error) = reader.read_to_string(&mut output) {
            assert_eq!(
                error.kind(),
                std::io::ErrorKind::ConnectionReset,
                "unexpected worker response read error"
            );
        }
        (stopped, response, output)
    }

    fn authenticated_request(token: &str, request: SessionRequest) -> Vec<u8> {
        let mut bytes = serde_json::to_vec(&AuthenticatedSessionRequest {
            token: token.to_string(),
            version: Some(env!("CARGO_PKG_VERSION").to_string()),
            request,
        })
        .unwrap();
        bytes.push(b'\n');
        bytes
    }

    #[test]
    fn worker_rejects_unauthenticated_stop_and_oversized_frame() {
        let root = tempdir().unwrap();
        let canonical_root = fs::canonicalize(root.path()).unwrap();
        let (stopped, response, _) = invoke_worker(
            &canonical_root,
            "worker-secret",
            br#"{"command":"stop"}
"#,
        );
        assert!(!stopped);
        assert_eq!(response.error.as_deref(), Some("unauthorized"));

        let mut oversized = vec![b' '; MAX_WORKER_REQUEST_BYTES];
        oversized.push(b'\n');
        let (stopped, response, _) = invoke_worker(&canonical_root, "worker-secret", &oversized);
        assert!(!stopped);
        assert!(response
            .error
            .as_deref()
            .is_some_and(|error| error.starts_with("invalid request frame")));
    }

    #[test]
    fn worker_confines_paths_and_accepts_authenticated_in_root_request() {
        let root = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let canonical_root = fs::canonicalize(root.path()).unwrap();
        let outside_config = outside.path().join("sgconfig.yml");
        fs::write(&outside_config, "language: python\n").unwrap();
        let hostile = authenticated_request(
            "worker-secret",
            SessionRequest::Scan {
                config_path: Some(outside_config.to_string_lossy().into_owned()),
            },
        );
        let (_, response, _) = invoke_worker(&canonical_root, "worker-secret", &hostile);
        assert!(response
            .error
            .as_deref()
            .is_some_and(|error| error.contains("escapes repository root")));

        let config = root.path().join("sgconfig.yml");
        fs::create_dir(root.path().join("rules")).unwrap();
        fs::write(
            root.path().join("rules").join("danger.yml"),
            "id: danger\nlanguage: python\npattern: danger\n",
        )
        .unwrap();
        fs::write(root.path().join("sample.py"), "danger()\n").unwrap();
        fs::write(
            &config,
            "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n",
        )
        .unwrap();
        let valid = authenticated_request(
            "worker-secret",
            SessionRequest::Scan {
                config_path: Some(config.to_string_lossy().into_owned()),
            },
        );
        let (_, response, output) = invoke_worker(&canonical_root, "worker-secret", &valid);
        assert!(response.success, "worker scan failed: {response:?}");
        assert_eq!(
            response.error, None,
            "authenticated in-root request rejected"
        );
        assert!(
            output.contains("[scan] rule=danger lang=python matches=1 files=1"),
            "expected scan output missing: {output}"
        );
        assert!(
            output.contains("Scan completed. rules=1 matched_rules=1 total_matches=1"),
            "expected scan summary missing: {output}"
        );
    }

    #[test]
    fn test_c3_f3_alternate_configs_with_identical_mtime_never_cross_contaminate_cache() {
        let dir = tempdir().unwrap();
        let root = dir.path();
        fs::create_dir(root.join("rules_a")).unwrap();
        fs::create_dir(root.join("rules_b")).unwrap();
        fs::write(
            root.join("rules_a").join("rule_a.yml"),
            "id: rule-a\nlanguage: python\npattern: alpha(1)\n",
        )
        .unwrap();
        fs::write(
            root.join("rules_b").join("rule_b.yml"),
            "id: rule-b\nlanguage: python\npattern: beta(2)\n",
        )
        .unwrap();
        fs::write(root.join("sample.py"), "alpha(1)\nbeta(2)\n").unwrap();

        let a_cfg = root.join("a.yml");
        let b_cfg = root.join("b.yml");
        fs::write(
            &a_cfg,
            "ruleDirs: [rules_a]\ntestDirs: []\nlanguage: python\n",
        )
        .unwrap();
        fs::write(
            &b_cfg,
            "ruleDirs: [rules_b]\ntestDirs: []\nlanguage: python\n",
        )
        .unwrap();

        let shared_mtime = SystemTime::UNIX_EPOCH + std::time::Duration::from_secs(1_700_000_000);
        fs::OpenOptions::new()
            .write(true)
            .open(&a_cfg)
            .unwrap()
            .set_modified(shared_mtime)
            .unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&b_cfg)
            .unwrap()
            .set_modified(shared_mtime)
            .unwrap();

        let run_scan = |cfg_name: &str| -> (AstWorkflowOrchestrator, String) {
            let orch = AstWorkflowOrchestrator::new_from(Some(cfg_name), root).unwrap();
            let data = orch.load_project_data().unwrap();
            let mut lang_to_files: HashMap<String, Vec<PathBuf>> = HashMap::new();
            for path_str in &data.candidate_files {
                let path = PathBuf::from(path_str);
                for lang in &["python", "javascript", "typescript", "rust"] {
                    if file_matches_language(&path, lang) {
                        lang_to_files
                            .entry((*lang).to_string())
                            .or_default()
                            .push(path.clone());
                    }
                }
            }
            let backend = AstBackend::new();
            let mut out = Vec::new();
            let ok =
                execute_ast_scan_core(&orch, &data, &backend, &lang_to_files, &mut out).unwrap();
            assert!(ok);
            (orch, String::from_utf8(out).unwrap())
        };

        // First run creates `.tg_cache/ast`; stabilize root mtime before A -> B -> A check.
        let (orch_a0, out_a0) = run_scan("a.yml");
        assert!(
            out_a0.contains("[scan] rule=rule-a lang=python matches=1 files=1"),
            "run A0 unexpected: {out_a0}"
        );
        let a_cache = orch_a0.get_cache_file();
        let (_, out_a1) = run_scan("a.yml");
        assert!(
            out_a1.contains("[scan] rule=rule-a lang=python matches=1 files=1"),
            "run A1 unexpected: {out_a1}"
        );
        let a_cache_mtime1 = fs::metadata(&a_cache).unwrap().modified().unwrap();

        let (orch_b, out_b) = run_scan("b.yml");
        assert!(
            out_b.contains("[scan] rule=rule-b lang=python matches=1 files=1"),
            "run B must execute rule-b, not cached rule-a: {out_b}"
        );
        assert!(
            !out_b.contains("rule=rule-a"),
            "run B must not execute rule-a: {out_b}"
        );
        let b_cache = orch_b.get_cache_file();
        assert_ne!(
            a_cache, b_cache,
            "a.yml and b.yml must use distinct cache files"
        );

        let (orch_a2, out_a2) = run_scan("a.yml");
        assert!(
            out_a2.contains("[scan] rule=rule-a lang=python matches=1 files=1"),
            "run A2 unexpected: {out_a2}"
        );
        let a_cache_mtime2 = fs::metadata(&a_cache).unwrap().modified().unwrap();
        assert_eq!(
            a_cache_mtime1, a_cache_mtime2,
            "run A2 should hit warm cache"
        );
        assert!(orch_a2.load_cache().unwrap().is_some());

        let a_bytes = fs::read(&a_cache).unwrap();
        fs::write(&b_cache, a_bytes).unwrap();
        assert!(
            orch_b.load_cache().unwrap().is_none(),
            "copying a.yml cache onto b.yml cache path must be rejected"
        );
    }

    #[test]
    fn test_c3_f3_resident_worker_switches_and_reloads_same_mtime_configs() {
        let dir = tempdir().unwrap();
        let root = dir.path();
        fs::create_dir(root.join("rules_a")).unwrap();
        fs::create_dir(root.join("rules_b")).unwrap();
        fs::write(
            root.join("rules_a").join("rule_a.yml"),
            "id: rule-a\nlanguage: python\npattern: alpha(1)\n",
        )
        .unwrap();
        fs::write(
            root.join("rules_b").join("rule_b.yml"),
            "id: rule-b\nlanguage: python\npattern: beta(2)\n",
        )
        .unwrap();
        fs::write(root.join("sample.py"), "alpha(1)\nbeta(2)\n").unwrap();

        let a_cfg = root.join("a.yml");
        let b_cfg = root.join("b.yml");
        fs::write(
            &a_cfg,
            "ruleDirs: [rules_a]\ntestDirs: []\nlanguage: python\n",
        )
        .unwrap();
        fs::write(
            &b_cfg,
            "ruleDirs: [rules_b]\ntestDirs: []\nlanguage: python\n",
        )
        .unwrap();

        let shared_mtime = SystemTime::UNIX_EPOCH + std::time::Duration::from_secs(1_700_000_000);
        for cfg in [&a_cfg, &b_cfg] {
            fs::OpenOptions::new()
                .write(true)
                .open(cfg)
                .unwrap()
                .set_modified(shared_mtime)
                .unwrap();
        }

        let mut worker = ResidentAstWorker::new();
        worker
            .ensure_project(Some(a_cfg.to_str().unwrap()))
            .unwrap();
        assert_eq!(worker.data.as_ref().unwrap().rule_specs[0].id, "rule-a");

        worker
            .ensure_project(Some(b_cfg.to_str().unwrap()))
            .unwrap();
        assert_eq!(worker.data.as_ref().unwrap().rule_specs[0].id, "rule-b");

        worker
            .ensure_project(Some(a_cfg.to_str().unwrap()))
            .unwrap();
        assert_eq!(worker.data.as_ref().unwrap().rule_specs[0].id, "rule-a");

        // Same-mtime in-place edit of a.yml to point to rules_b must invalidate worker state too.
        fs::write(
            &a_cfg,
            "ruleDirs: [rules_b]\ntestDirs: []\nlanguage: python\n",
        )
        .unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&a_cfg)
            .unwrap()
            .set_modified(shared_mtime)
            .unwrap();
        worker
            .ensure_project(Some(a_cfg.to_str().unwrap()))
            .unwrap();
        assert_eq!(
            worker.data.as_ref().unwrap().rule_specs[0].id,
            "rule-b",
            "same-mtime edit to a.yml must refresh ResidentAstWorker data"
        );
    }

    #[test]
    fn test_c3_f9_discover_rules_tests_and_files_propagate_walker_and_canonicalize_errors() {
        let dir = tempdir().unwrap();
        let root = dir.path();
        fs::create_dir(root.join("rules")).unwrap();
        fs::create_dir(root.join("tests")).unwrap();
        fs::write(
            root.join("sgconfig.yml"),
            "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
        )
        .unwrap();
        fs::write(
            root.join("rules").join("rule1.yml"),
            "id: rule1\nlanguage: python\npattern: danger\n",
        )
        .unwrap();
        fs::write(
            root.join("tests").join("test1.yml"),
            "id: test1\nruleId: rule1\ninvalid: ['danger(1)']\n",
        )
        .unwrap();
        fs::write(root.join("a_sample.py"), "danger(1)\n").unwrap();
        fs::write(root.join("b_sample.py"), "safe(2)\n").unwrap();

        let orchestrator = AstWorkflowOrchestrator::new_from(None, root).unwrap();
        let config = orchestrator.load_config().unwrap();
        let canonical_root = fs::canonicalize(root).unwrap();

        let rule_entries = walkdir::WalkDir::new(root.join("rules"))
            .into_iter()
            .map(|r| r.map_err(anyhow::Error::from))
            .chain(std::iter::once(Err(anyhow::anyhow!(
                "injected rule walker error"
            ))));
        assert!(orchestrator
            .discover_rules_from_entries(&config, rule_entries)
            .is_err());

        let test_entries = walkdir::WalkDir::new(root.join("tests"))
            .into_iter()
            .map(|r| r.map_err(anyhow::Error::from))
            .chain(std::iter::once(Err(anyhow::anyhow!(
                "injected test walker error"
            ))));
        assert!(orchestrator
            .discover_tests_from_entries(test_entries)
            .is_err());

        let build_file_walker = || {
            ignore::WalkBuilder::new(root)
                .hidden(true)
                .git_ignore(true)
                .parents(true)
                .ignore(true)
                .filter_entry(|e| e.file_name() != ".tg_cache")
                .build()
        };
        let walker_err = || {
            ignore::Error::Io(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "injected file walker error",
            ))
        };
        assert!(orchestrator
            .discover_files_with(
                &canonical_root,
                build_file_walker().chain(std::iter::once(Err(walker_err()))),
                |path| fs::canonicalize(path),
            )
            .is_err());

        let seen_py = std::sync::atomic::AtomicUsize::new(0);
        let vanish_after_one = |path: &Path| {
            if path.extension().and_then(|s| s.to_str()) == Some("py")
                && seen_py.fetch_add(1, std::sync::atomic::Ordering::SeqCst) >= 1
            {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::NotFound,
                    "candidate file vanished",
                ));
            }
            fs::canonicalize(path)
        };
        assert!(orchestrator
            .discover_files_with(&canonical_root, build_file_walker(), vanish_after_one)
            .is_err());

        let assert_no_cache = || {
            let cache_dir = orchestrator.get_cache_dir();
            if cache_dir.exists() {
                let has_json = fs::read_dir(&cache_dir)
                    .unwrap()
                    .map(|e| e.unwrap())
                    .any(|e| e.path().extension().and_then(|s| s.to_str()) == Some("json"));
                assert!(!has_json, "no cache file may be written on discovery error");
            }
        };

        assert!(orchestrator
            .load_project_data_with(
                |cfg| {
                    let entries = walkdir::WalkDir::new(root.join("rules"))
                        .into_iter()
                        .map(|r| r.map_err(anyhow::Error::from))
                        .chain(std::iter::once(Err(anyhow::anyhow!("injected rule err"))));
                    orchestrator.discover_rules_from_entries(cfg, entries)
                },
                |cfg| orchestrator.discover_tests_with_digests(cfg),
                |cfg| orchestrator.discover_files(cfg),
            )
            .is_err());
        assert_no_cache();

        assert!(orchestrator
            .load_project_data_with(
                |cfg| orchestrator.discover_rules_with_digests(cfg),
                |cfg| orchestrator.discover_tests_with_digests(cfg),
                |_| {
                    orchestrator.discover_files_with(
                        &canonical_root,
                        build_file_walker().chain(std::iter::once(Err(walker_err()))),
                        |path| fs::canonicalize(path),
                    )
                },
            )
            .is_err());
        assert_no_cache();

        // Positive control: clean discovery succeeds, writes cache, and scans cleanly.
        let data = orchestrator.load_project_data().unwrap();
        assert_eq!(data.rule_specs.len(), 1);
        assert_eq!(data.test_data.len(), 1);
        assert!(data.candidate_files.len() >= 2);
        assert!(orchestrator.get_cache_file().exists());

        let mut lang_to_files: HashMap<String, Vec<PathBuf>> = HashMap::new();
        let py_files = data
            .candidate_files
            .iter()
            .map(PathBuf::from)
            .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("py"))
            .collect();
        lang_to_files.insert("python".to_string(), py_files);
        let mut out = Vec::new();
        assert!(execute_ast_scan_core(
            &orchestrator,
            &data,
            &AstBackend::new(),
            &lang_to_files,
            &mut out
        )
        .unwrap());
        let stdout = String::from_utf8(out).unwrap();
        assert!(
            stdout.contains("[scan] rule=rule1 lang=python matches=1 files=1"),
            "unexpected scan output: {stdout}"
        );

        // Edge cases: missing optional rule/test dirs skip cleanly; symlinked file in tree skips cleanly.
        let missing_cfg = AstProjectConfig {
            rule_dirs: vec!["missing_rules".into()],
            test_dirs: vec!["missing_tests".into()],
            language: "python".into(),
        };
        assert_eq!(
            orchestrator.discover_rules(&missing_cfg).unwrap().0.len(),
            0
        );
        assert_eq!(
            orchestrator.discover_tests(&missing_cfg).unwrap().0.len(),
            0
        );

        let link_path = root.join("link_sample.py");
        #[cfg(unix)]
        let linked = std::os::unix::fs::symlink(root.join("a_sample.py"), &link_path).is_ok();
        #[cfg(windows)]
        let linked =
            std::os::windows::fs::symlink_file(root.join("a_sample.py"), &link_path).is_ok();
        if linked {
            let (files, _) = orchestrator.discover_files(&config).unwrap();
            assert!(!files.iter().any(|f| f.ends_with("link_sample.py")));
        }
    }

    #[test]
    fn test_c3_f17_alias_languages_match_canonical_in_scan_and_test() {
        let cases = [
            ("python", "py", "py", "alpha(1)", "other(1)"),
            ("javascript", "js", "js", "alpha(1);", "other(1);"),
            ("typescript", "ts", "ts", "alpha(1);", "other(1);"),
            ("rust", "rs", "rs", "fn f(){alpha(1);}", "fn f(){other(1);}"),
        ];
        for (canon, alias, ext, bad, good) in cases {
            let mut outs = Vec::new();
            for lang in [canon, alias] {
                for cfg_lvl in [false, true] {
                    let dir = tempdir().unwrap();
                    let r = dir.path();
                    fs::create_dir_all(r.join("rules")).unwrap();
                    fs::create_dir_all(r.join("tests")).unwrap();
                    let w = |p: &str, c: String| fs::write(r.join(p), c).unwrap();
                    let cl = if cfg_lvl { lang } else { "python" };
                    let mut rl = String::new();
                    if !cfg_lvl {
                        rl = format!("language: {lang}\n");
                    }
                    let cy = format!("ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: {cl}\n");
                    let ty = format!("id: t1\nruleId: r1\nvalid: [{good:?}]\ninvalid: [{bad:?}]\n");
                    w("sgconfig.yml", cy);
                    w("rules/r1.yml", format!("id: r1\n{rl}pattern: alpha\n"));
                    w("tests/t1.yml", ty);
                    w(&format!("sample.{ext}"), format!("{bad}\n"));
                    let orch = AstWorkflowOrchestrator::new_from(None, r).unwrap();
                    let rs = orch.discover_rules(&orch.load_config().unwrap()).unwrap().0;
                    assert_eq!(rs[0].language, canon);
                    let data = orch.load_project_data().unwrap();
                    let l2f =
                        HashMap::from([(canon.into(), vec![r.join(format!("sample.{ext}"))])]);
                    let (mut so, mut to, b) = (Vec::new(), Vec::new(), AstBackend::new());
                    assert!(execute_ast_scan_core(&orch, &data, &b, &l2f, &mut so).unwrap());
                    assert!(execute_ast_test_core(&orch, &data, &b, &mut to).unwrap());
                    let p = crate::clean_windows_extended_path(&orch.config_path);
                    let ss = String::from_utf8(so).unwrap().replace(&p, "<C>");
                    let ts = String::from_utf8(to).unwrap().replace(&p, "<C>");
                    assert!(ss.contains(&format!("[scan] rule=r1 lang={canon} matches=1 files=1")));
                    assert!(ts.contains("All tests passed. cases=2"));
                    outs.push((ss, ts));
                }
            }
            assert_eq!(outs[0], outs[2]);
            assert_eq!(outs[1], outs[3]);
        }
    }

    #[test]
    fn test_c3_f17_unsupported_language_fails_closed() {
        let chk = |e: anyhow::Error| assert!(e.to_string().contains("Unsupported AST language"));
        for bad in ["cobol", "dart"] {
            let dir = tempdir().unwrap();
            let cfg_p = dir.path().join("sgconfig.yml");
            fs::write(&cfg_p, "language: python\n").unwrap();
            let orch = AstWorkflowOrchestrator::new_from(None, dir.path()).unwrap();
            let mut data = orch.load_project_data().unwrap();
            fs::write(&cfg_p, format!("language: {bad}\n")).unwrap();
            chk(orch.load_config().unwrap_err());
            let raw = format!("id: r1\nlanguage: {bad}\npattern: alpha\n");
            let yml: serde_yaml::Value = serde_yaml::from_str(&raw).unwrap();
            let c = config_for_tests();
            let r = orch.parse_rule_item(&yml, &yml, &c, Path::new("b.yml"), None);
            chk(r.unwrap_err());
            let spec_v = serde_json::json!({"id":"r1","pattern":"alpha","language":bad});
            data.rule_specs = vec![serde_json::from_value(spec_v).unwrap()];
            let (b, mut out, empty) = (AstBackend::new(), Vec::new(), HashMap::new());
            chk(execute_ast_scan_core(&orch, &data, &b, &empty, &mut out).unwrap_err());
            let (tmp, k, s) = (tempdir().unwrap(), "k".into(), "alpha".into());
            let bts = BatchTestSnippet {
                case_key: k,
                snippet: s,
                expected_match: true,
            };
            chk(execute_batched_tests(&b, &tmp, &["alpha".into()], bad, &[bts]).unwrap_err());
        }
    }

    #[cfg(unix)]
    #[test]
    fn test_c3_f9_unix_unreadable_subdir_propagates_and_writes_no_cache() {
        use std::os::unix::fs::PermissionsExt;

        if unsafe { libc::geteuid() } == 0 {
            return;
        }

        let dir = tempdir().unwrap();
        let root = dir.path();
        let rules_dir = root.join("rules");
        let locked_dir = root.join("src").join("locked");
        fs::create_dir(&rules_dir).unwrap();
        fs::create_dir_all(&locked_dir).unwrap();
        fs::write(
            root.join("sgconfig.yml"),
            "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n",
        )
        .unwrap();
        fs::write(
            rules_dir.join("rule1.yml"),
            "id: rule1\nlanguage: python\npattern: danger(x)\n",
        )
        .unwrap();
        fs::write(locked_dir.join("secret.py"), "danger(1)\n").unwrap();

        let orchestrator = AstWorkflowOrchestrator::new_from(None, root).unwrap();
        fs::set_permissions(&locked_dir, fs::Permissions::from_mode(0o000)).unwrap();
        let result = orchestrator.load_project_data();
        fs::set_permissions(&locked_dir, fs::Permissions::from_mode(0o755)).unwrap();

        assert!(
            result.is_err(),
            "unreadable source subdir must fail discovery"
        );
        assert!(
            !orchestrator.get_cache_file().exists(),
            "cache file must not be created on discovery error"
        );
    }

    #[test]
    fn test_c3_f4_composite_rule_test_evaluates_all_any_members_with_logical_or() {
        let dir = tempdir().unwrap();
        let r = dir.path();
        fs::create_dir_all(r.join("rules")).unwrap();
        fs::create_dir_all(r.join("tests")).unwrap();
        fs::write(
            r.join("sgconfig.yml"),
            "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
        )
        .unwrap();
        fs::write(
            r.join("rules/calls.yml"),
            "id: calls\nlanguage: python\nrule:\n  any:\n    - pattern: 'alpha()'\n    - pattern: 'beta()'\n",
        )
        .unwrap();
        fs::write(
            r.join("tests/t1.yml"),
            "id: t1\nruleId: calls\nvalid: ['gamma()']\ninvalid: ['alpha()', 'beta()', 'alpha()\\nbeta()']\n",
        )
        .unwrap();

        let orch = AstWorkflowOrchestrator::new_from(None, r).unwrap();
        let data = orch.load_project_data().unwrap();
        let backend = AstBackend::new();
        let mut out = Vec::new();
        let ok = execute_ast_test_core(&orch, &data, &backend, &mut out).unwrap();
        let stdout = String::from_utf8(out).unwrap();
        assert!(ok, "Case A must pass: {stdout}");
        assert!(stdout.contains("All tests passed. cases=4"), "{stdout}");

        fs::write(
            r.join("tests/t1.yml"),
            "id: t1\nruleId: calls\nvalid: ['beta()']\n",
        )
        .unwrap();
        let data_b = orch.load_project_data().unwrap();
        let mut out_b = Vec::new();
        let ok_b = execute_ast_test_core(&orch, &data_b, &backend, &mut out_b).unwrap();
        let stdout_b = String::from_utf8(out_b).unwrap();
        assert!(!ok_b, "Case B must fail: {stdout_b}");
        assert!(
            stdout_b.contains("[test] FAIL")
                && stdout_b.contains("expected no match, got match for snippet \"beta()\""),
            "{stdout_b}"
        );
        assert!(stdout_b.contains("cases=1 failures=1"), "{stdout_b}");

        let mixed = AstRuleSpec {
            id: "mixed".into(),
            pattern: "alpha".into(),
            patterns: vec!["alpha".into(), "beta(1)".into()],
            severity: "warning".into(),
            message: String::new(),
            language: "python".into(),
        };
        let hints = orch.precompute_orchestration_hints(&[mixed]);
        assert_eq!(hints["backend_hints"]["mixed"], "AstGrepWrapperBackend");
    }
}

#[cfg(test)]
#[path = "../backend_ast_workflow_scan_tests.rs"]
mod scan_tests;

#[cfg(test)]
#[path = "../backend_ast_workflow_scaffold_tests.rs"]
mod scaffold_tests;
