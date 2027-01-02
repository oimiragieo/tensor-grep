use std::collections::HashMap;
use std::fs;
use std::time::UNIX_EPOCH;
use tempfile::tempdir;
use tensor_grep_rs::backend_ast::{AstBackend, RewriteEdit, RewritePlan};

fn file_mtime_ns(path: &std::path::Path) -> u64 {
    fs::metadata(path)
        .unwrap()
        .modified()
        .unwrap()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos() as u64
}

#[test]
fn test_apply_rewrites_refuses_same_mtime_content_change_without_writing_any_file() {
    let dir = tempdir().unwrap();
    let a_path = dir.path().join("a.py");
    let b_path = dir.path().join("b.py");
    fs::write(&a_path, "x = foo()\n").unwrap();
    fs::write(&b_path, "y = foo()\n").unwrap();

    let backend = AstBackend::new();
    let plan = backend
        .plan_rewrites("foo()", "baz()", "python", dir.path().to_str().unwrap())
        .unwrap();
    assert_eq!(plan.edits.len(), 2);
    assert!(
        plan.edits.iter().all(|edit| edit
            .planned_file_sha256
            .as_deref()
            .is_some_and(|d| d.len() == 64)),
        "all planned edits should carry a 64-hex SHA-256 file digest"
    );

    let orig_mtime = fs::metadata(&b_path).unwrap().modified().unwrap();
    fs::write(&b_path, "y = bar()\n").unwrap();
    fs::OpenOptions::new()
        .write(true)
        .open(&b_path)
        .unwrap()
        .set_modified(orig_mtime)
        .unwrap();
    assert_eq!(
        fs::metadata(&b_path).unwrap().modified().unwrap(),
        orig_mtime
    );

    let error = AstBackend::apply_rewrites(&plan)
        .expect_err("apply_rewrites must refuse same-mtime stale content change");
    let message = format!("{error:#}");
    assert!(
        message.contains("stale") || message.contains("mismatch") || message.contains("digest"),
        "unexpected error message: {message}"
    );
    assert_eq!(
        fs::read_to_string(&a_path).unwrap(),
        "x = foo()\n",
        "a.py must remain unmodified when b.py is stale"
    );
    assert_eq!(
        fs::read_to_string(&b_path).unwrap(),
        "y = bar()\n",
        "b.py must not be overwritten when stale"
    );
}

#[test]
fn test_apply_rewrites_refuses_outside_range_same_mtime_edit_via_file_digest() {
    let dir = tempdir().unwrap();
    let a_path = dir.path().join("a.py");
    fs::write(&a_path, "# comment one\nx = foo()\n").unwrap();

    let backend = AstBackend::new();
    let plan = backend
        .plan_rewrites("foo()", "baz()", "python", dir.path().to_str().unwrap())
        .unwrap();
    assert_eq!(plan.edits.len(), 1);

    let orig_mtime = fs::metadata(&a_path).unwrap().modified().unwrap();
    fs::write(&a_path, "# comment two\nx = foo()\n").unwrap();
    fs::OpenOptions::new()
        .write(true)
        .open(&a_path)
        .unwrap()
        .set_modified(orig_mtime)
        .unwrap();
    assert_eq!(
        fs::metadata(&a_path).unwrap().modified().unwrap(),
        orig_mtime
    );

    let error = AstBackend::apply_rewrites(&plan)
        .expect_err("apply_rewrites must refuse outside-range same-mtime edit via file digest");
    let message = format!("{error:#}");
    assert!(
        message.contains("stale") || message.contains("digest") || message.contains("sha256"),
        "unexpected error message: {message}"
    );
    assert_eq!(
        fs::read_to_string(&a_path).unwrap(),
        "# comment two\nx = foo()\n",
        "a.py must remain untouched after digest mismatch"
    );
}

#[test]
fn test_rewrite_source_with_edits_refuses_original_text_mismatch_even_without_digest() {
    let dir = tempdir().unwrap();
    let a_path = dir.path().join("a.py");
    fs::write(&a_path, "x = foo()\n").unwrap();
    let orig_mtime = fs::metadata(&a_path).unwrap().modified().unwrap();
    let planned_mtime_ns = file_mtime_ns(&a_path);

    let plan = RewritePlan {
        version: 1,
        routing_backend: "AstBackend",
        routing_reason: "ast-native",
        sidecar_used: false,
        pattern: "foo()".to_string(),
        replacement: "baz()".to_string(),
        lang: "python".to_string(),
        total_files_scanned: 1,
        total_edits: 1,
        edits: vec![RewriteEdit {
            id: "e0000:a.py:4-9".to_string(),
            file: a_path.clone(),
            planned_mtime_ns,
            planned_file_sha256: None,
            expected_file_sha256: None,
            line: 1,
            byte_range: 4..9,
            original_text: "foo()".to_string(),
            replacement_text: "baz()".to_string(),
            metavar_env: HashMap::new(),
        }],
        rejected_overlaps: Vec::new(),
        unparsed: None,
    };

    fs::write(&a_path, "x = bar()\n").unwrap();
    fs::OpenOptions::new()
        .write(true)
        .open(&a_path)
        .unwrap()
        .set_modified(orig_mtime)
        .unwrap();
    assert_eq!(
        fs::metadata(&a_path).unwrap().modified().unwrap(),
        orig_mtime
    );

    let error = AstBackend::apply_rewrites(&plan)
        .expect_err("apply_rewrites must refuse original_text mismatch even without digest");
    let message = format!("{error:#}");
    assert!(
        message.contains("stale") || message.contains("mismatch") || message.contains("expected"),
        "unexpected error message: {message}"
    );
    assert_eq!(fs::read_to_string(&a_path).unwrap(), "x = bar()\n");
}

#[test]
fn test_apply_rewrites_succeeds_when_unchanged_including_utf8_bom() {
    const UTF8_BOM: &[u8; 3] = b"\xEF\xBB\xBF";
    let dir = tempdir().unwrap();
    let normal_path = dir.path().join("normal.py");
    let bom_path = dir.path().join("bom.py");
    fs::write(&normal_path, "x = foo()\n").unwrap();
    let mut bom_bytes = UTF8_BOM.to_vec();
    bom_bytes.extend_from_slice(b"y = foo()\n");
    fs::write(&bom_path, bom_bytes).unwrap();

    let backend = AstBackend::new();
    let plan = backend
        .plan_rewrites("foo()", "baz()", "python", dir.path().to_str().unwrap())
        .unwrap();
    assert_eq!(plan.edits.len(), 2);
    assert!(
        plan.edits.iter().all(|edit| edit
            .planned_file_sha256
            .as_deref()
            .is_some_and(|d| d.len() == 64)),
        "all planned edits should carry a 64-hex SHA-256 file digest"
    );

    let applied = AstBackend::apply_rewrites(&plan).unwrap();
    assert_eq!(applied, 2);
    assert_eq!(fs::read_to_string(&normal_path).unwrap(), "x = baz()\n");
    let mut expected_bom = UTF8_BOM.to_vec();
    expected_bom.extend_from_slice(b"y = baz()\n");
    assert_eq!(fs::read(&bom_path).unwrap(), expected_bom);
}

#[test]
fn test_verify_rewrite_edits_handles_non_char_boundary_utf8_without_panic() {
    let dir = tempdir().unwrap();
    let a_path = dir.path().join("a.py");
    fs::write(&a_path, "a\n").unwrap();

    let backend = AstBackend::new();
    let plan = backend
        .plan_rewrites("a", "x", "python", a_path.to_str().unwrap())
        .unwrap();
    assert_eq!(plan.edits.len(), 1);
    assert_eq!(plan.edits[0].byte_range, 0..1);

    // Overwrite with 2-byte UTF-8 character 'é' (0xC3 0xA9) so byte index 1 is mid-char.
    fs::write(&a_path, "é\n").unwrap();

    let result = plan.verify(&backend).unwrap();
    assert_eq!(result.total_edits, 1);
    assert_eq!(result.verified, 0);
    assert_eq!(result.mismatches.len(), 1);
    assert_eq!(result.mismatches[0].expected, "x");
    assert_eq!(result.mismatches[0].actual, "\u{FFFD}");
}

#[test]
fn test_verify_rewrite_edits_preserves_offset_delta_after_out_of_bounds_or_mismatch() {
    let dir = tempdir().unwrap();
    let a_path = dir.path().join("a.py");
    // Bytes: "xxxxxok\n" (len 8); "ok" is at 5..7.
    fs::write(&a_path, "xxxxxok\n").unwrap();
    let planned_mtime_ns = file_mtime_ns(&a_path);

    let plan = RewritePlan {
        version: 1,
        routing_backend: "AstBackend",
        routing_reason: "ast-native",
        sidecar_used: false,
        pattern: "p".to_string(),
        replacement: "r".to_string(),
        lang: "python".to_string(),
        total_files_scanned: 1,
        total_edits: 3,
        edits: vec![
            // Edit 1: out of bounds (adjusted_end = 20 > 8), edit_delta = 20 - 100 = -80.
            RewriteEdit {
                id: "e1".to_string(),
                file: a_path.clone(),
                planned_mtime_ns,
                planned_file_sha256: None,
                expected_file_sha256: None,
                line: 1,
                byte_range: 0..100,
                original_text: "x".repeat(100),
                replacement_text: "r".repeat(20),
                metavar_env: HashMap::new(),
            },
            // Edit 2: adjusted_start = 75 - 80 = -5 (underflow), edit_delta = 10 - 1 = +9.
            RewriteEdit {
                id: "e2".to_string(),
                file: a_path.clone(),
                planned_mtime_ns,
                planned_file_sha256: None,
                expected_file_sha256: None,
                line: 2,
                byte_range: 75..76,
                original_text: "y".to_string(),
                replacement_text: "1234567890".to_string(),
                metavar_env: HashMap::new(),
            },
            // Edit 3: adjusted_start = 76 + (-80 + 9) = 5..7 -> matches "ok".
            RewriteEdit {
                id: "e3".to_string(),
                file: a_path.clone(),
                planned_mtime_ns,
                planned_file_sha256: None,
                expected_file_sha256: None,
                line: 3,
                byte_range: 76..78,
                original_text: "zz".to_string(),
                replacement_text: "ok".to_string(),
                metavar_env: HashMap::new(),
            },
        ],
        rejected_overlaps: Vec::new(),
        unparsed: None,
    };

    let backend = AstBackend::new();
    let result = plan.verify(&backend).unwrap();
    assert_eq!(result.total_edits, 3);
    assert_eq!(result.verified, 1);
    assert_eq!(result.mismatches.len(), 2);
    assert_eq!(result.mismatches[0].edit_id, "e1");
    assert!(result.mismatches[0].actual.starts_with("<out of bounds:"));
    assert_eq!(result.mismatches[1].edit_id, "e2");
    assert!(result.mismatches[1].actual.starts_with("<out of bounds:"));
}

#[test]
fn test_verify_rewrite_edits_succeeds_on_multibyte_utf8_match() {
    let dir = tempdir().unwrap();
    let a_path = dir.path().join("a.py");
    fs::write(&a_path, "x = foo()\n").unwrap();

    let backend = AstBackend::new();
    let plan = backend
        .plan_and_apply("foo()", "\"é\"", "python", a_path.to_str().unwrap())
        .unwrap();
    assert_eq!(plan.edits.len(), 1);
    assert_eq!(fs::read_to_string(&a_path).unwrap(), "x = \"é\"\n");

    let result = plan.verify(&backend).unwrap();
    assert_eq!(result.total_edits, 1);
    assert_eq!(result.verified, 1);
    assert!(result.mismatches.is_empty());
}

#[test]
fn test_tg_run_single_and_batch_apply_verify_positive_controls() {
    use serde_json::Value;
    use std::process::Command;

    let dir = tempdir().unwrap();
    let single_json = dir.path().join("single_json.py");
    let single_text = dir.path().join("single_text.py");
    let batch_json = dir.path().join("batch_json.py");
    let batch_text = dir.path().join("batch_text.py");
    for file in [&single_json, &single_text, &batch_json, &batch_text] {
        fs::write(file, "x = foo()\n").unwrap();
    }
    let batch_cfg = dir.path().join("batch.json");
    fs::write(
        &batch_cfg,
        r#"{"verify": true, "rewrites": [{"lang": "python", "pattern": "foo()", "replacement": "baz()"}]}"#,
    )
    .unwrap();

    let out_single_json = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--lang",
            "python",
            "--rewrite",
            "baz()",
            "--apply",
            "--verify",
            "--json",
            "foo()",
            single_json.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(out_single_json.status.success());
    let parsed_single: Value = serde_json::from_slice(&out_single_json.stdout).unwrap();
    assert_eq!(parsed_single["verification"]["verified"], 1);
    assert_eq!(
        parsed_single["verification"]["mismatches"]
            .as_array()
            .unwrap()
            .len(),
        0
    );

    let out_single_text = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--lang",
            "python",
            "--rewrite",
            "baz()",
            "--apply",
            "--verify",
            "foo()",
            single_text.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(out_single_text.status.success());
    assert!(
        String::from_utf8_lossy(&out_single_text.stderr).contains("[verify] 1/1 edits verified")
    );

    let out_batch_json = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--batch-rewrite",
            batch_cfg.to_str().unwrap(),
            "--apply",
            "--verify",
            "--json",
            batch_json.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(out_batch_json.status.success());
    let parsed_batch: Value = serde_json::from_slice(&out_batch_json.stdout).unwrap();
    assert_eq!(parsed_batch["verification"]["verified"], 1);
    assert_eq!(
        parsed_batch["verification"]["mismatches"]
            .as_array()
            .unwrap()
            .len(),
        0
    );

    let out_batch_text = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--batch-rewrite",
            batch_cfg.to_str().unwrap(),
            "--apply",
            "--verify",
            batch_text.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(out_batch_text.status.success());
    assert!(String::from_utf8_lossy(&out_batch_text.stderr).contains("[verify] 1/1 edits verified"));
}

#[test]
fn test_tg_run_rejects_verify_without_apply() {
    use std::process::Command;

    let dir = tempdir().unwrap();
    let file_path = dir.path().join("sample.py");
    fs::write(&file_path, "main()\n").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--json",
            "--verify",
            "main()",
            file_path.to_str().unwrap(),
        ])
        .output()
        .unwrap();

    assert_eq!(
        output.status.code(),
        Some(2),
        "expected exit 2, got {:?}; stdout={}\nstderr={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("--apply"),
        "expected error mentioning --apply, got stderr={stderr}"
    );
}

#[test]
fn test_tg_run_rejects_extra_positional_path() {
    use std::process::Command;

    let dir = tempdir().unwrap();
    let file1 = dir.path().join("one.py");
    let file2 = dir.path().join("two.py");
    fs::write(&file1, "main()\n").unwrap();
    fs::write(&file2, "main()\n").unwrap();

    for args in [
        vec![
            "run",
            "main()",
            file1.to_str().unwrap(),
            file2.to_str().unwrap(),
        ],
        vec![
            "run",
            "--pattern",
            "main()",
            file1.to_str().unwrap(),
            file2.to_str().unwrap(),
        ],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args(&args)
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(2),
            "args={args:?} expected exit 2, got {:?}; stdout={}\nstderr={}",
            output.status.code(),
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains("at most") && stderr.contains("positional"),
            "args={args:?} expected positional cardinality error, got stderr={stderr}"
        );
    }
}

#[test]
fn test_tg_run_rejects_apply_diff_interactive_audit_manifest_without_rewrite() {
    use std::process::Command;

    let dir = tempdir().unwrap();
    let file_path = dir.path().join("sample.py");
    let manifest_path = dir.path().join("audit.json");
    fs::write(&file_path, "main()\n").unwrap();

    let cases: &[&[&str]] = &[
        &["run", "--apply", "main()", file_path.to_str().unwrap()],
        &["run", "--diff", "main()", file_path.to_str().unwrap()],
        &[
            "run",
            "--interactive",
            "main()",
            file_path.to_str().unwrap(),
        ],
        &[
            "run",
            "--audit-manifest",
            manifest_path.to_str().unwrap(),
            "main()",
            file_path.to_str().unwrap(),
        ],
    ];

    for args in cases {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args(*args)
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(2),
            "args={args:?} expected exit 2, got {:?}; stdout={}\nstderr={}",
            output.status.code(),
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }
    assert!(
        !manifest_path.exists(),
        "audit manifest must not be created when validation fails"
    );
}

#[test]
fn test_tg_run_rejects_audit_signing_key_without_audit_manifest() {
    use std::process::Command;

    let dir = tempdir().unwrap();
    let file_path = dir.path().join("sample.py");
    let key_path = dir.path().join("signing.key");
    fs::write(&file_path, "foo()\n").unwrap();
    fs::write(&key_path, "secret").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--rewrite",
            "bar()",
            "--apply",
            "--audit-signing-key",
            key_path.to_str().unwrap(),
            "foo()",
            file_path.to_str().unwrap(),
        ])
        .output()
        .unwrap();

    assert_eq!(
        output.status.code(),
        Some(2),
        "expected exit 2, got {:?}; stdout={}\nstderr={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        fs::read_to_string(&file_path).unwrap(),
        "foo()\n",
        "source file must remain untouched when validation rejects the command"
    );
}

#[test]
fn test_tg_run_accepts_valid_search_and_rewrite_apply_verify() {
    use serde_json::Value;
    use std::process::Command;

    let dir = tempdir().unwrap();
    let search_file = dir.path().join("search.py");
    let rewrite_file = dir.path().join("rewrite.py");
    fs::write(&search_file, "main()\n").unwrap();
    fs::write(&rewrite_file, "foo()\n").unwrap();

    let search_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["run", "--json", "main()", search_file.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(
        search_out.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&search_out.stderr)
    );
    let search_json: Value = serde_json::from_slice(&search_out.stdout).unwrap();
    assert_eq!(search_json["total_matches"], 1);

    let rewrite_out = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args([
            "run",
            "--rewrite",
            "bar()",
            "--apply",
            "--verify",
            "foo()",
            rewrite_file.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(
        rewrite_out.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&rewrite_out.stderr)
    );
    assert_eq!(fs::read_to_string(&rewrite_file).unwrap(), "bar()\n");
    assert!(String::from_utf8_lossy(&rewrite_out.stderr).contains("[verify] 1/1 edits verified"));
}

#[test]
fn test_apply_rewrites_refuses_aliased_paths_to_same_physical_file() {
    let dir = tempdir().unwrap();
    let abs_path = fs::canonicalize(dir.path()).unwrap().join("a.py");
    let original = "x = foo()\ny = foo()\n";
    fs::write(&abs_path, original).unwrap();
    let orig_mtime = fs::metadata(&abs_path).unwrap().modified().unwrap();
    let planned_mtime_ns = orig_mtime.duration_since(UNIX_EPOCH).unwrap().as_nanos() as u64;

    // Construct an alias path (`dir/sub/../a.py`) that stays distinct under `PathBuf::eq`
    // across both POSIX and Windows yet refers to the exact same physical file.
    let sub = dir.path().join("sub");
    fs::create_dir(&sub).unwrap();
    let alias_path = sub.join("..").join("a.py");
    assert_ne!(alias_path, abs_path);

    let plan = RewritePlan {
        version: 1,
        routing_backend: "AstBackend",
        routing_reason: "ast-native",
        sidecar_used: false,
        pattern: "foo()".to_string(),
        replacement: "baz()".to_string(),
        lang: "python".to_string(),
        total_files_scanned: 1,
        total_edits: 2,
        edits: vec![
            RewriteEdit {
                id: "e0000:a.py:4-9".to_string(),
                file: alias_path,
                planned_mtime_ns,
                planned_file_sha256: None,
                expected_file_sha256: None,
                line: 1,
                byte_range: 4..9,
                original_text: "foo()".to_string(),
                replacement_text: "baz()".to_string(),
                metavar_env: HashMap::new(),
            },
            RewriteEdit {
                id: "e0001:a.py:14-19".to_string(),
                file: abs_path.clone(),
                planned_mtime_ns,
                planned_file_sha256: None,
                expected_file_sha256: None,
                line: 2,
                byte_range: 14..19,
                original_text: "foo()".to_string(),
                replacement_text: "qux()".to_string(),
                metavar_env: HashMap::new(),
            },
        ],
        rejected_overlaps: Vec::new(),
        unparsed: None,
    };

    let error = AstBackend::apply_rewrites(&plan)
        .expect_err("apply_rewrites must refuse aliased paths referring to the same physical file");
    let message = format!("{error:#}");
    assert!(
        message.contains("aliased") || message.contains("same physical file"),
        "unexpected error message: {message}"
    );
    assert_eq!(
        fs::read_to_string(&abs_path).unwrap(),
        original,
        "aliased rewrite refusal must leave the file untouched"
    );
}

#[test]
fn test_tg_run_rejects_diff_combined_with_apply_or_verify() {
    use std::process::Command;

    let dir = tempdir().unwrap();
    let file_path = dir.path().join("sample.py");
    fs::write(&file_path, "foo()\n").unwrap();

    for args in [
        vec![
            "run",
            "--rewrite",
            "bar()",
            "--apply",
            "--diff",
            "--verify",
            "foo()",
            file_path.to_str().unwrap(),
        ],
        vec![
            "run",
            "--rewrite",
            "bar()",
            "--update-all",
            "--diff",
            "foo()",
            file_path.to_str().unwrap(),
        ],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args(&args)
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(2),
            "args={args:?} expected exit 2, got {:?}; stdout={}\nstderr={}",
            output.status.code(),
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains("--diff"),
            "expected error mentioning --diff, got stderr={stderr}"
        );
    }
    assert_eq!(
        fs::read_to_string(&file_path).unwrap(),
        "foo()\n",
        "file must remain untouched when --diff is combined with --apply/--update-all"
    );
}

#[test]
fn test_tg_run_rejects_lone_existing_path_without_pattern() {
    use std::process::Command;

    let dir = tempdir().unwrap();
    let existing = dir.path().join("existing.py");
    let other = dir.path().join("other.py");
    fs::write(&existing, "existing()\n").unwrap();
    fs::write(&other, "other()\n").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args(["run", "--rewrite", "bar()", "--apply", "existing.py"])
        .output()
        .unwrap();

    assert_eq!(
        output.status.code(),
        Some(2),
        "expected exit 2, got {:?}; stdout={}\nstderr={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("existing path") && stderr.contains("PATTERN"),
        "expected existing path / missing pattern error, got stderr={stderr}"
    );
    assert_eq!(fs::read_to_string(&existing).unwrap(), "existing()\n");
    assert_eq!(fs::read_to_string(&other).unwrap(), "other()\n");
}

#[test]
fn test_verify_rewrite_rejects_unapplied_shortening_and_passes_after_apply() {
    let dir = tempdir().unwrap();
    let file_path = dir.path().join("shorten.py");
    fs::write(&file_path, "foo()").unwrap();

    let backend = AstBackend::new();
    let plan = backend
        .plan_rewrites("foo()", "foo", "python", file_path.to_str().unwrap())
        .unwrap();
    assert_eq!(plan.total_edits, 1);

    let before = plan.verify(&backend).unwrap();
    assert_eq!(before.verified, 0);
    assert_eq!(before.mismatches.len(), 1);

    AstBackend::apply_rewrites(&plan).unwrap();
    assert_eq!(fs::read_to_string(&file_path).unwrap(), "foo");

    let after = plan.verify(&backend).unwrap();
    assert_eq!(after.verified, 1);
    assert!(after.mismatches.is_empty());
}

#[test]
fn test_verify_rewrite_rejects_unapplied_deletion_and_passes_after_apply() {
    let dir = tempdir().unwrap();
    let file_path = dir.path().join("delete.py");
    fs::write(&file_path, "foo()").unwrap();

    let backend = AstBackend::new();
    let plan = backend
        .plan_rewrites("foo()", "", "python", file_path.to_str().unwrap())
        .unwrap();
    assert_eq!(plan.total_edits, 1);

    let before = plan.verify(&backend).unwrap();
    assert_eq!(before.verified, 0);
    assert_eq!(before.mismatches.len(), 1);

    AstBackend::apply_rewrites(&plan).unwrap();
    assert_eq!(fs::read_to_string(&file_path).unwrap(), "");

    let after = plan.verify(&backend).unwrap();
    assert_eq!(after.verified, 1);
    assert!(after.mismatches.is_empty());
}
