use super::*;
use tempfile::tempdir;

fn orchestrator(root: &Path) -> AstWorkflowOrchestrator {
    AstWorkflowOrchestrator {
        root_dir: root.to_path_buf(),
        config_path: root.join("sgconfig.yml"),
    }
}

fn config() -> AstProjectConfig {
    AstProjectConfig {
        rule_dirs: vec!["rules".to_string()],
        test_dirs: vec!["tests".to_string()],
        language: "python".to_string(),
    }
}

const CONSTRAINED_RULES: &[&str] = &[
    "id: r1\nlanguage: python\nrule:\n  any:\n    - pattern: foo()\n  not:\n    pattern: bar()\n",
    "id: r2\nlanguage: python\nrule:\n  any:\n    - pattern: foo()\n      not:\n        pattern: bar()\n",
    "id: r3\nlanguage: python\nrule:\n  any:\n    - rule:\n        pattern: foo()\n        not:\n          pattern: bar()\n",
    "id: r4\nlanguage: python\nrule:\n  any:\n    - rule:\n        pattern: foo()\n      not:\n        pattern: bar()\n",
    "id: r5\nlanguage: python\nrule:\n  pattern: $A\nconstraints:\n  A:\n    regex: ^foo\n",
    "id: r6\nlanguage: python\npattern: foo()\nrule:\n  not:\n    pattern: bar()\n",
    "id: r7\nlanguage: python\nrule:\n  pattern: foo()\n  not:\n    pattern: bar()\n",
];

#[test]
fn c16_b1_rejects_constrained_rules_in_yaml_and_json() {
    let dir = tempdir().unwrap();
    let orch = orchestrator(dir.path());
    let cfg = config();

    for raw in CONSTRAINED_RULES {
        let yaml_val: serde_yaml::Value = serde_yaml::from_str(raw).unwrap();
        assert!(
            orch.extract_rule_member_patterns(&yaml_val).is_none(),
            "YAML must fail closed for:\n{raw}"
        );
        assert!(
            orch.parse_rule_item(&yaml_val, &yaml_val, &cfg, Path::new("r.yml"), Some(0))
                .is_err(),
            "parse_rule_item must error rather than silently drop:\n{raw}"
        );

        let json_val: serde_json::Value = serde_json::to_value(&yaml_val).unwrap();
        assert!(
            orch.extract_rule_member_patterns_json(&json_val).is_none(),
            "JSON must fail closed for:\n{raw}"
        );
        assert!(
            workflow_rules::reject_constrained_rule_json(&json_val, "case-1").is_err(),
            "reject_constrained_rule_json must error for:\n{raw}"
        );
    }

    // Positive controls remain accepted.
    for simple in [
        "id: ok1\nlanguage: python\nrule:\n  pattern: foo()\n",
        "id: ok2\nlanguage: python\nrule:\n  any:\n    - pattern: foo()\n    - rule:\n        pattern: bar()\n",
    ] {
        let yaml_val: serde_yaml::Value = serde_yaml::from_str(simple).unwrap();
        let json_val: serde_json::Value = serde_json::to_value(&yaml_val).unwrap();
        assert!(orch.extract_rule_member_patterns(&yaml_val).is_some());
        assert!(orch.extract_rule_member_patterns_json(&json_val).is_some());
    }
}

#[test]
fn c16_b1_mixed_rule_file_errors_instead_of_dropping_constrained_rule() {
    let dir = tempdir().unwrap();
    let rules_dir = dir.path().join("rules");
    fs::create_dir_all(&rules_dir).unwrap();
    fs::write(
        rules_dir.join("mixed.yml"),
        "rules:\n\
         \x20 - id: simple\n\
         \x20   language: python\n\
         \x20   pattern: ok()\n\
         \x20 - id: constrained\n\
         \x20   language: python\n\
         \x20   rule:\n\
         \x20     any:\n\
         \x20       - pattern: bad()\n\
         \x20     not:\n\
         \x20       pattern: safe()\n",
    )
    .unwrap();
    let orch = orchestrator(dir.path());
    let err = orch
        .discover_rules(&config())
        .expect_err("mixed file must error rather than silently drop constrained rule");
    assert!(
        err.to_string().contains("constrained"),
        "unexpected error: {err}"
    );
}

#[test]
fn c16_b1_test_case_with_constrained_rule_does_not_fall_back_to_rule_id() {
    let dir = tempdir().unwrap();
    let orch = orchestrator(dir.path());
    let data = ProjectDataV6 {
        project_cfg: serde_json::json!({ "language": "python" }),
        rule_specs: vec![AstRuleSpec {
            id: "r1".to_string(),
            pattern: "foo()".to_string(),
            patterns: Vec::new(),
            severity: "warning".to_string(),
            message: String::new(),
            language: "python".to_string(),
        }],
        candidate_files: Vec::new(),
        test_data: vec![serde_json::json!({
            "file": "tests/t.yml",
            "cases": [{
                "id": "c1",
                "ruleId": "r1",
                "rule": {
                    "any": [{ "pattern": "foo()" }],
                    "not": { "pattern": "bar()" }
                },
                "invalid": ["foo()"]
            }]
        })],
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
    };
    let mut out = Vec::new();
    let passed = execute_ast_test_core(&orch, &data, &AstBackend::new(), &mut out).unwrap();
    assert!(
        !passed,
        "constrained test case must fail closed, not pass via ruleId fallback"
    );
    let rendered = String::from_utf8_lossy(&out);
    assert!(
        rendered.contains("unsupported constraints"),
        "expected unsupported constraints message, got: {rendered}"
    );
}

#[test]
fn c16_b1_test_case_with_all_or_not_rule_does_not_fall_back_to_rule_id() {
    let dir = tempdir().unwrap();
    let orch = orchestrator(dir.path());
    for (case_id, rule_json) in [
        (
            "all-only",
            serde_json::json!({ "all": [{ "pattern": "foo()" }, { "pattern": "bar()" }] }),
        ),
        (
            "not-only",
            serde_json::json!({ "not": { "pattern": "bar()" } }),
        ),
        (
            "any-with-all",
            serde_json::json!({ "any": [{ "all": [{ "pattern": "foo()" }] }] }),
        ),
    ] {
        let data = ProjectDataV6 {
            project_cfg: serde_json::json!({ "language": "python" }),
            rule_specs: vec![AstRuleSpec {
                id: "r1".to_string(),
                pattern: "foo()".to_string(),
                patterns: Vec::new(),
                severity: "warning".to_string(),
                message: String::new(),
                language: "python".to_string(),
            }],
            candidate_files: Vec::new(),
            test_data: vec![serde_json::json!({
                "file": "tests/t.yml",
                "cases": [{
                    "id": case_id,
                    "ruleId": "r1",
                    "rule": rule_json,
                    "invalid": ["foo()"]
                }]
            })],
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
        };
        let mut out = Vec::new();
        let passed = execute_ast_test_core(&orch, &data, &AstBackend::new(), &mut out).unwrap();
        assert!(
            !passed,
            "{case_id} test case must fail closed, not pass via ruleId fallback"
        );
        let rendered = String::from_utf8_lossy(&out);
        assert!(
            rendered.contains("unsupported rule body"),
            "expected unsupported rule body message for {case_id}, got: {rendered}"
        );
    }

    // Positive control: plain ruleId-only case (no explicit `rule`) still resolves r1.
    let pos_data = ProjectDataV6 {
        project_cfg: serde_json::json!({ "language": "python" }),
        rule_specs: vec![AstRuleSpec {
            id: "r1".to_string(),
            pattern: "foo()".to_string(),
            patterns: Vec::new(),
            severity: "warning".to_string(),
            message: String::new(),
            language: "python".to_string(),
        }],
        candidate_files: Vec::new(),
        test_data: vec![serde_json::json!({
            "file": "tests/t.yml",
            "cases": [{
                "id": "plain-ref",
                "ruleId": "r1",
                "invalid": ["foo()"]
            }]
        })],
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
    };
    let mut out = Vec::new();
    let passed = execute_ast_test_core(&orch, &pos_data, &AstBackend::new(), &mut out).unwrap();
    assert!(
        passed,
        "ruleId-only case must keep working: {}",
        String::from_utf8_lossy(&out)
    );
}

#[test]
fn c17_f02_discover_tests_expands_yaml_merge_keys() {
    let dir = tempdir().unwrap();
    let tests_dir = dir.path().join("tests");
    fs::create_dir_all(&tests_dir).unwrap();
    let orch = orchestrator(dir.path());
    let cfg = config();
    let rule_specs = vec![AstRuleSpec {
        id: "r1".to_string(),
        pattern: "foo()".to_string(),
        patterns: Vec::new(),
        severity: "warning".to_string(),
        message: String::new(),
        language: "python".to_string(),
    }];
    let run_tests = |file_name: &str, body: &str| {
        for entry in fs::read_dir(&tests_dir).unwrap() {
            fs::remove_file(entry.unwrap().path()).unwrap();
        }
        fs::write(tests_dir.join(file_name), body).unwrap();
        let (test_data, _) = orch.discover_tests(&cfg).unwrap();
        let data = ProjectDataV6 {
            project_cfg: serde_json::json!({ "language": "python" }),
            rule_specs: rule_specs.clone(),
            candidate_files: Vec::new(),
            test_data,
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
        };
        let mut out = Vec::new();
        let passed = execute_ast_test_core(&orch, &data, &AstBackend::new(), &mut out).unwrap();
        (passed, String::from_utf8_lossy(&out).into_owned())
    };

    let (rule_passed, rule_out) = run_tests(
        "constrained_rule_merge.yml",
        "defaults: &defaults\n\
         \x20 rule:\n\
         \x20   any:\n\
         \x20     - pattern: foo()\n\
         \x20   not:\n\
         \x20     pattern: bar()\n\
         tests:\n\
         \x20 - <<: *defaults\n\
         \x20   id: c1\n\
         \x20   ruleId: r1\n\
         \x20   invalid: [\"foo()\"]\n",
    );
    assert!(
        !rule_passed && rule_out.contains("unsupported constraints"),
        "expected merged constrained rule rejection, got passed={rule_passed}: {rule_out}"
    );

    let (constraints_passed, constraints_out) = run_tests(
        "constraints_merge.yml",
        "defaults: &defaults\n\
         \x20 constraints:\n\
         \x20   A:\n\
         \x20     regex: ^foo\n\
         tests:\n\
         \x20 - <<: *defaults\n\
         \x20   id: c2\n\
         \x20   ruleId: r1\n\
         \x20   invalid: [\"foo()\"]\n",
    );
    assert!(
        !constraints_passed && constraints_out.contains("unsupported top-level constraints"),
        "expected merged constraints rejection, got passed={constraints_passed}: {constraints_out}"
    );

    let (plain_passed, plain_out) = run_tests(
        "plain_merge.yml",
        "defaults: &defaults\n\
         \x20 ruleId: r1\n\
         tests:\n\
         \x20 - <<: *defaults\n\
         \x20   id: ok1\n\
         \x20   invalid: [\"foo()\"]\n",
    );
    assert!(
        plain_passed,
        "expected plain merged test case to pass, got: {plain_out}"
    );
}

#[test]
fn c18_f01_chained_yaml_merge_keys_expand_and_fail_closed() {
    let dir = tempdir().unwrap();
    let rules_dir = dir.path().join("rules");
    let tests_dir = dir.path().join("tests");
    fs::create_dir_all(&rules_dir).unwrap();
    fs::create_dir_all(&tests_dir).unwrap();
    let orch = orchestrator(dir.path());
    let cfg = config();

    // Chained merge in discover_tests: case -> *mid -> *base (containing constrained rule).
    fs::write(
        tests_dir.join("chained_constrained.yml"),
        "base: &base\n\
         \x20 rule:\n\
         \x20   any:\n\
         \x20     - pattern: foo()\n\
         \x20   not:\n\
         \x20     pattern: bar()\n\
         mid: &mid\n\
         \x20 <<: *base\n\
         \x20 ruleId: r1\n\
         tests:\n\
         \x20 - <<: *mid\n\
         \x20   id: chained-constrained\n\
         \x20   invalid: [\"foo()\"]\n",
    )
    .unwrap();
    let (test_data, _) = orch.discover_tests(&cfg).unwrap();
    let data = ProjectDataV6 {
        project_cfg: serde_json::json!({ "language": "python" }),
        rule_specs: vec![AstRuleSpec {
            id: "r1".to_string(),
            pattern: "foo()".to_string(),
            patterns: Vec::new(),
            severity: "warning".to_string(),
            message: String::new(),
            language: "python".to_string(),
        }],
        candidate_files: Vec::new(),
        test_data,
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
    };
    let mut out = Vec::new();
    let passed = execute_ast_test_core(&orch, &data, &AstBackend::new(), &mut out).unwrap();
    let rendered = String::from_utf8_lossy(&out);
    assert!(
        !passed && rendered.contains("unsupported constraints"),
        "chained merge with constrained rule must fail closed, got passed={passed}: {rendered}"
    );

    // Chained merge in discover_rules: rule -> *mid -> *base (both plain and constrained).
    fs::write(
        rules_dir.join("chained_plain.yml"),
        "base: &base\n\
         \x20 language: python\n\
         \x20 pattern: chained_ok()\n\
         mid: &mid\n\
         \x20 <<: *base\n\
         \x20 severity: error\n\
         rules:\n\
         \x20 - <<: *mid\n\
         \x20   id: chained-rule\n",
    )
    .unwrap();
    let (specs, _) = orch.discover_rules(&cfg).unwrap();
    assert_eq!(specs.len(), 1);
    assert_eq!(specs[0].id, "chained-rule");
    assert_eq!(specs[0].pattern, "chained_ok()");
    assert_eq!(specs[0].severity, "error");

    fs::write(
        rules_dir.join("chained_constrained.yml"),
        "base: &base\n\
         \x20 constraints:\n\
         \x20   A:\n\
         \x20     regex: ^foo\n\
         mid: &mid\n\
         \x20 <<: *base\n\
         \x20 language: python\n\
         rules:\n\
         \x20 - <<: *mid\n\
         \x20   id: bad-chained\n\
         \x20   pattern: $A\n",
    )
    .unwrap();
    let err = orch
        .discover_rules(&cfg)
        .expect_err("chained merge introducing constraints must be rejected");
    assert!(
        err.to_string().contains("constraints"),
        "unexpected error: {err}"
    );

    // Fail closed on non-mapping merge element and depth overflow.
    let mut bad_seq: serde_yaml::Value = serde_yaml::from_str("<<:\n  - 123\na: 1\n").unwrap();
    assert!(apply_yaml_merges_deep(&mut bad_seq, YAML_MERGE_MAX_DEPTH).is_err());

    let mut deep: serde_yaml::Value =
        serde_yaml::from_str("base: &b\n  x: 1\nout:\n  <<: *b\n").unwrap();
    assert!(apply_yaml_merges_deep(&mut deep, 1).is_err());

    let mut over_budget = serde_yaml::Value::Sequence(vec![serde_yaml::Value::Null; 100_001]);
    let err = apply_yaml_merges_deep(&mut over_budget, YAML_MERGE_MAX_DEPTH)
        .expect_err("node budget overflow must fail closed");
    assert!(
        err.to_string().contains("node limit"),
        "unexpected error: {err}"
    );
}
