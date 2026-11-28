use serde_json::Value;
use std::fs;
use std::process::Command;
use tempfile::tempdir;

#[test]
fn test_audit_verify_strips_windows_extended_length_prefix() {
    let dir = tempdir().unwrap();
    let file_path = dir.path().join("sample.py");
    fs::write(&file_path, "def add(x, y): return x + y\n").unwrap();
    let audit_manifest_path = dir.path().join("rewrite-audit.json");
    let signing_key_path = dir.path().join("audit.key");
    fs::write(&signing_key_path, b"super-secret-key").unwrap();

    let apply_output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("run")
        .arg("--lang")
        .arg("python")
        .arg("--rewrite")
        .arg("lambda $$$ARGS: $EXPR")
        .arg("--apply")
        .arg("--verify")
        .arg("--json")
        .arg("--audit-manifest")
        .arg(&audit_manifest_path)
        .arg("--audit-signing-key")
        .arg(&signing_key_path)
        .arg("def $F($$$ARGS): return $EXPR")
        .arg(&file_path)
        .output()
        .unwrap();
    assert!(
        apply_output.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&apply_output.stderr)
    );

    let verify_output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("audit-verify")
        .arg(&audit_manifest_path)
        .arg("--signing-key")
        .arg(&signing_key_path)
        .arg("--json")
        .output()
        .unwrap();
    assert!(
        verify_output.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&verify_output.stderr)
    );

    let parsed: Value = serde_json::from_slice(&verify_output.stdout).unwrap();
    assert_eq!(parsed["valid"], true);
    let manifest_path = parsed["manifest_path"].as_str().unwrap();
    assert!(
        !manifest_path.starts_with(r"\\?\"),
        "manifest_path should strip Windows extended prefix: {manifest_path:?}"
    );
    let key_path = parsed["signing_key_path"].as_str().unwrap();
    assert!(
        !key_path.starts_with(r"\\?\"),
        "signing_key_path should strip Windows extended prefix: {key_path:?}"
    );
}

#[test]
fn test_audit_verify_missing_manifest_json_emits_structured_error() {
    let dir = tempdir().unwrap();
    let missing = dir.path().join("missing.json");

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("audit-verify")
        .arg(&missing)
        .arg("--json")
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));
    let stdout = String::from_utf8_lossy(&output.stdout);
    let parsed: Value = serde_json::from_str(&stdout).unwrap_or_else(|err| {
        panic!("expected valid JSON on stdout, got error {err}: {stdout:?}");
    });
    assert_eq!(parsed["version"], 1);
    assert_eq!(parsed["schema_version"], 1);
    assert_eq!(parsed["routing_backend"], "AuditManifest");
    assert_eq!(parsed["routing_reason"], "audit-manifest-verify");
    assert_eq!(parsed["sidecar_used"], false);
    assert_eq!(parsed["valid"], false);
    assert_eq!(parsed["error"]["code"], "not_found");
    assert!(!parsed["errors"].as_array().unwrap().is_empty());

    let invalid = dir.path().join("invalid.json");
    fs::write(&invalid, "{invalid-json").unwrap();
    let invalid_output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("audit-verify")
        .arg(&invalid)
        .arg("--json")
        .output()
        .unwrap();
    assert_eq!(invalid_output.status.code(), Some(1));
    let invalid_parsed: Value = serde_json::from_slice(&invalid_output.stdout).unwrap();
    assert_eq!(invalid_parsed["routing_backend"], "AuditManifest");
    assert_eq!(invalid_parsed["routing_reason"], "audit-manifest-verify");
    assert_eq!(invalid_parsed["sidecar_used"], false);
    assert_eq!(invalid_parsed["valid"], false);
    assert_eq!(invalid_parsed["error"]["code"], "invalid_input");
    let reported = invalid_parsed["manifest_path"].as_str().unwrap();
    assert!(!reported.starts_with(r"\\?\"));
}

#[test]
fn test_search_broad_generated_scan_refuses_direct_venv_and_allows_opt_in() {
    let dir = tempdir().unwrap();
    let venv = dir.path().join(".venv");
    fs::create_dir_all(&venv).unwrap();
    fs::write(venv.join("dep.py"), "def compute_tax():\n    return 1\n").unwrap();

    let refused = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("search")
        .arg("compute_tax")
        .arg(&venv)
        .output()
        .unwrap();
    assert_eq!(
        refused.status.code(),
        Some(2),
        "stdout={} stderr={}",
        String::from_utf8_lossy(&refused.stdout),
        String::from_utf8_lossy(&refused.stderr)
    );
    assert!(String::from_utf8_lossy(&refused.stderr).contains("broad generated-root scan refused"));

    let allowed = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("search")
        .arg("compute_tax")
        .arg(&venv)
        .arg("--allow-broad-generated-scan")
        .arg("--no-ignore")
        .output()
        .unwrap();
    assert_eq!(
        allowed.status.code(),
        Some(0),
        "stdout={} stderr={}",
        String::from_utf8_lossy(&allowed.stdout),
        String::from_utf8_lossy(&allowed.stderr)
    );
    assert!(String::from_utf8_lossy(&allowed.stdout).contains("compute_tax"));

    let bounded = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("search")
        .arg("compute_tax")
        .arg(&venv)
        .arg("--max-depth")
        .arg("1")
        .arg("--no-ignore")
        .output()
        .unwrap();
    assert_eq!(
        bounded.status.code(),
        Some(0),
        "stdout={} stderr={}",
        String::from_utf8_lossy(&bounded.stdout),
        String::from_utf8_lossy(&bounded.stderr)
    );
    assert!(String::from_utf8_lossy(&bounded.stdout).contains("compute_tax"));

    let hyphen_alias = dir.path().join("-deps");
    #[cfg(windows)]
    {
        let nm = dir.path().join("node_modules");
        fs::create_dir_all(&nm).unwrap();
        let _ = std::process::Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(&hyphen_alias)
            .arg(&nm)
            .output()
            .unwrap();
    }
    #[cfg(not(windows))]
    {
        let nm = dir.path().join("node_modules");
        fs::create_dir_all(&nm).unwrap();
        std::os::unix::fs::symlink(&nm, &hyphen_alias).unwrap();
    }
    if hyphen_alias.is_dir() {
        let hyphen_refused = Command::new(env!("CARGO_BIN_EXE_tg"))
            .current_dir(dir.path())
            .arg("search")
            .arg("compute_tax")
            .arg("--")
            .arg("-deps")
            .output()
            .unwrap();
        assert_eq!(hyphen_refused.status.code(), Some(2));
        let _ = fs::remove_dir(&hyphen_alias);
    }
}
