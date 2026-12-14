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
            line: 1,
            byte_range: 4..9,
            original_text: "foo()".to_string(),
            replacement_text: "baz()".to_string(),
            metavar_env: HashMap::new(),
        }],
        rejected_overlaps: Vec::new(),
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
