use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::thread::sleep;
use std::time::Duration;
use tempfile::tempdir;

fn tg() -> Command {
    Command::new(env!("CARGO_BIN_EXE_tg"))
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .to_path_buf()
}

fn repo_python() -> PathBuf {
    let windows = repo_root().join(".venv").join("Scripts").join("python.exe");
    if windows.exists() {
        return windows;
    }

    repo_root().join(".venv").join("bin").join("python")
}

fn setup_mock_project(dir: &Path) {
    fs::write(
        dir.join("sgconfig.yml"),
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
    )
    .unwrap();

    let rules_dir = dir.join("rules");
    fs::create_dir(&rules_dir).unwrap();
    fs::write(
        rules_dir.join("rule1.yml"),
        "id: rule1\nlanguage: python\nrule:\n  pattern: 'x = 1'\n",
    )
    .unwrap();

    let tests_dir = dir.join("tests");
    fs::create_dir(&tests_dir).unwrap();
    fs::write(
        tests_dir.join("test1.yml"),
        "id: test1\nruleId: rule1\ninvalid: ['x = 1']\n",
    )
    .unwrap();

    fs::write(dir.join("src.py"), "x = 1\n").unwrap();
}

fn run_scan(dir: &Path) -> (i32, String, String) {
    let output = tg()
        .current_dir(dir)
        .arg("scan")
        .env("TG_SIDECAR_PYTHON", repo_python())
        .output()
        .unwrap();

    (
        output.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&output.stdout).to_string(),
        String::from_utf8_lossy(&output.stderr).to_string(),
    )
}

#[test]
fn test_cache_creation_and_reuse() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());

    let cache_file = dir
        .path()
        .join(".tg_cache")
        .join("ast")
        .join("project_data_v6.json");
    assert!(!cache_file.exists());

    // First scan creates cache. Might change root_dir mtime.
    run_scan(dir.path());
    assert!(cache_file.exists());

    // Second scan: if root_dir mtime changed on first run, this might still rebuild.
    // But after this, it should be stable.
    run_scan(dir.path());
    let mtime1 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    // Third scan MUST reuse cache
    sleep(Duration::from_millis(100));
    let (code, stdout, stderr) = run_scan(dir.path());
    assert_eq!(code, 0, "Scan failed: {}{}", stdout, stderr);
    let mtime2 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    assert_eq!(mtime1, mtime2, "Cache should be reused on subsequent scans");
}

#[test]
fn test_cache_invalidation_on_config_change() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    run_scan(dir.path());

    let cache_file = dir
        .path()
        .join(".tg_cache")
        .join("ast")
        .join("project_data_v6.json");
    let mtime1 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    sleep(Duration::from_millis(1100)); // Ensure mtime change is detectable
    fs::write(
        dir.path().join("sgconfig.yml"),
        "ruleDirs: [rules]\nlanguage: rust\n",
    )
    .unwrap();

    run_scan(dir.path());
    let mtime2 = fs::metadata(&cache_file).unwrap().modified().unwrap();
    assert!(mtime2 > mtime1);
}

#[test]
fn test_cache_invalidation_on_rule_change() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    run_scan(dir.path());

    let cache_file = dir
        .path()
        .join(".tg_cache")
        .join("ast")
        .join("project_data_v6.json");
    let mtime1 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    sleep(Duration::from_millis(1100));
    fs::write(
        dir.path().join("rules").join("rule1.yml"),
        "id: rule1\nlanguage: python\nrule:\n  pattern: 'y = 2'\n",
    )
    .unwrap();

    run_scan(dir.path());
    let mtime2 = fs::metadata(&cache_file).unwrap().modified().unwrap();
    assert!(mtime2 > mtime1);
}

#[test]
fn test_cache_invalidation_on_test_change() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    run_scan(dir.path());

    let cache_file = dir
        .path()
        .join(".tg_cache")
        .join("ast")
        .join("project_data_v6.json");
    let mtime1 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    sleep(Duration::from_millis(1100));
    fs::write(
        dir.path().join("tests").join("test1.yml"),
        "id: test1\nruleId: rule1\ninvalid: ['x = 2']\n",
    )
    .unwrap();

    run_scan(dir.path());
    let mtime2 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    assert!(
        mtime2 > mtime1,
        "Cache should be invalidated when a test file changes"
    );
}

#[test]
fn test_cache_invalidation_on_new_file() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    run_scan(dir.path());

    let cache_file = dir
        .path()
        .join(".tg_cache")
        .join("ast")
        .join("project_data_v6.json");
    let mtime1 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    sleep(Duration::from_millis(1100));
    fs::write(dir.path().join("new_file.py"), "z = 3\n").unwrap();

    run_scan(dir.path());
    let mtime2 = fs::metadata(&cache_file).unwrap().modified().unwrap();

    // Adding a file to root_dir changes root_dir's mtime, which is in tree_dirs
    assert!(
        mtime2 > mtime1,
        "Cache should be invalidated when a new file is added to a tracked directory"
    );
}

#[test]
fn test_c3_f3_cli_scan_and_test_alternate_configs_a_b_a() {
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

    fs::create_dir(root.join("tests_a")).unwrap();
    fs::create_dir(root.join("tests_b")).unwrap();
    fs::write(
        root.join("tests_a").join("test_a.yml"),
        "id: test-a\nruleId: rule-a\nvalid:\n  - 'ok()'\ninvalid:\n  - 'alpha(1)'\n",
    )
    .unwrap();
    fs::write(
        root.join("tests_b").join("test_b.yml"),
        "id: test-b\nruleId: rule-b\nvalid:\n  - 'ok()'\n  - 'alpha(1)'\ninvalid:\n  - 'beta(2)'\n",
    )
    .unwrap();

    fs::write(root.join("src.py"), "alpha(1)\nbeta(2)\nbeta(2)\n").unwrap();

    let a_cfg = root.join("a.yml");
    let b_cfg = root.join("b.yml");
    fs::write(
        &a_cfg,
        "ruleDirs: [rules_a]\ntestDirs: [tests_a]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        &b_cfg,
        "ruleDirs: [rules_b]\ntestDirs: [tests_b]\nlanguage: python\n",
    )
    .unwrap();

    let shared_mtime = std::time::SystemTime::UNIX_EPOCH + Duration::from_secs(1_700_000_000);
    for cfg in [&a_cfg, &b_cfg] {
        fs::OpenOptions::new()
            .write(true)
            .open(cfg)
            .unwrap()
            .set_modified(shared_mtime)
            .unwrap();
    }

    let run_cmd = |subcmd: &str, cfg_name: &str| -> (i32, String, String) {
        let output = tg()
            .current_dir(root)
            .args([subcmd, "--config", cfg_name])
            .env("TG_SIDECAR_PYTHON", repo_python())
            .output()
            .unwrap();
        (
            output.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&output.stdout).to_string(),
            String::from_utf8_lossy(&output.stderr).to_string(),
        )
    };

    let (code_a1, out_a1, err_a1) = run_cmd("scan", "a.yml");
    assert_eq!(code_a1, 0, "scan a.yml failed: {out_a1}{err_a1}");
    assert!(
        out_a1.contains("[scan] rule=rule-a lang=python matches=1 files=1"),
        "scan A1 unexpected: {out_a1}"
    );
    assert!(
        out_a1.contains("Scan completed. rules=1 matched_rules=1 total_matches=1"),
        "scan A1 summary unexpected: {out_a1}"
    );

    let (code_b, out_b, err_b) = run_cmd("scan", "b.yml");
    assert_eq!(code_b, 0, "scan b.yml failed: {out_b}{err_b}");
    assert!(
        out_b.contains("[scan] rule=rule-b lang=python matches=2 files=1"),
        "scan B must report rule-b matches=2: {out_b}"
    );
    assert!(
        out_b.contains("Scan completed. rules=1 matched_rules=1 total_matches=2"),
        "scan B summary unexpected: {out_b}"
    );
    assert!(
        !out_b.contains("rule=rule-a"),
        "scan B leaked rule-a: {out_b}"
    );

    let (code_a2, out_a2, err_a2) = run_cmd("scan", "a.yml");
    assert_eq!(code_a2, 0, "scan a.yml (2nd) failed: {out_a2}{err_a2}");
    assert!(
        out_a2.contains("[scan] rule=rule-a lang=python matches=1 files=1"),
        "scan A2 unexpected: {out_a2}"
    );
    assert!(
        !out_a2.contains("rule=rule-b"),
        "scan A2 leaked rule-b: {out_a2}"
    );

    let (tcode_a, tout_a, terr_a) = run_cmd("test", "a.yml");
    assert_eq!(tcode_a, 0, "test a.yml failed: {tout_a}{terr_a}");
    assert!(
        tout_a.contains("All tests passed. cases=2"),
        "test A unexpected: {tout_a}"
    );

    let (tcode_b, tout_b, terr_b) = run_cmd("test", "b.yml");
    assert_eq!(tcode_b, 0, "test b.yml failed: {tout_b}{terr_b}");
    assert!(
        tout_b.contains("All tests passed. cases=3"),
        "test B unexpected: {tout_b}"
    );
}

#[test]
fn test_c3_f17_cli_scan_and_test_accept_py_js_ts_rs_aliases_and_reject_cobol() {
    for (canonical, alias, ext, bad_code, good_code) in [
        ("python", "py", "py", "alpha(1)\n", "other(1)\n"),
        ("javascript", "js", "js", "alpha(1);\n", "other(1);\n"),
        ("typescript", "ts", "ts", "alpha(1);\n", "other(1);\n"),
        (
            "rust",
            "rs",
            "rs",
            "fn main() { alpha(1); }\n",
            "fn main() { other(1); }\n",
        ),
    ] {
        let dir = tempdir().unwrap();
        let root = dir.path();
        fs::create_dir_all(root.join("rules")).unwrap();
        fs::create_dir_all(root.join("tests")).unwrap();
        fs::write(
            root.join("sgconfig.yml"),
            format!("ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: {alias}\n"),
        )
        .unwrap();
        fs::write(
            root.join("rules/r1.yml"),
            format!("id: r1\nlanguage: {alias}\npattern: alpha\n"),
        )
        .unwrap();
        fs::write(
            root.join("tests/t1.yml"),
            format!(
                "id: t1\nruleId: r1\nvalid:\n  - {:?}\ninvalid:\n  - {:?}\n",
                good_code.trim(),
                bad_code.trim()
            ),
        )
        .unwrap();
        fs::write(root.join(format!("sample.{ext}")), bad_code).unwrap();

        let (scan_code, scan_out, scan_err) = run_scan(root);
        assert_eq!(
            scan_code, 0,
            "scan failed for {alias}: {scan_out}{scan_err}"
        );
        assert!(
            scan_out.contains(&format!(
                "[scan] rule=r1 lang={canonical} matches=1 files=1"
            )),
            "unexpected scan output for {alias}: {scan_out}"
        );

        let test_output = tg()
            .current_dir(root)
            .arg("test")
            .env("TG_SIDECAR_PYTHON", repo_python())
            .output()
            .unwrap();
        let test_code = test_output.status.code().unwrap_or(-1);
        let test_out = String::from_utf8_lossy(&test_output.stdout);
        let test_err = String::from_utf8_lossy(&test_output.stderr);
        assert_eq!(
            test_code, 0,
            "test failed for {alias}: {test_out}{test_err}"
        );
        assert!(
            test_out.contains("All tests passed. cases=2"),
            "unexpected test output for {alias}: {test_out}"
        );
    }

    let bad_dir = tempdir().unwrap();
    let bad_root = bad_dir.path();
    fs::create_dir_all(bad_root.join("rules")).unwrap();
    fs::create_dir_all(bad_root.join("tests")).unwrap();
    fs::write(
        bad_root.join("sgconfig.yml"),
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: cobol\n",
    )
    .unwrap();
    fs::write(
        bad_root.join("rules/r1.yml"),
        "id: r1\nlanguage: cobol\npattern: alpha\n",
    )
    .unwrap();
    fs::write(
        bad_root.join("tests/t1.yml"),
        "id: t1\nruleId: r1\ninvalid: ['alpha']\n",
    )
    .unwrap();

    let (bad_scan_code, bad_scan_out, bad_scan_err) = run_scan(bad_root);
    assert_ne!(
        bad_scan_code, 0,
        "cobol scan must fail closed: {bad_scan_out}{bad_scan_err}"
    );
    assert!(
        format!("{bad_scan_out}{bad_scan_err}").contains("cobol"),
        "cobol scan error must mention cobol: {bad_scan_out}{bad_scan_err}"
    );

    let bad_test_output = tg()
        .current_dir(bad_root)
        .arg("test")
        .env("TG_SIDECAR_PYTHON", repo_python())
        .output()
        .unwrap();
    let bad_test_code = bad_test_output.status.code().unwrap_or(-1);
    let bad_test_out = String::from_utf8_lossy(&bad_test_output.stdout);
    let bad_test_err = String::from_utf8_lossy(&bad_test_output.stderr);
    assert_ne!(
        bad_test_code, 0,
        "cobol test must fail closed: {bad_test_out}{bad_test_err}"
    );
    assert!(
        format!("{bad_test_out}{bad_test_err}").contains("cobol"),
        "cobol test error must mention cobol: {bad_test_out}{bad_test_err}"
    );

    // Case/whitespace variations, zero-file py project, case-level cobol, empty language, and non-4-lang go test.
    let edge_dir = tempdir().unwrap();
    let edge_root = edge_dir.path();
    fs::create_dir_all(edge_root.join("rules")).unwrap();
    fs::create_dir_all(edge_root.join("tests")).unwrap();
    fs::write(
        edge_root.join("sgconfig.yml"),
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: \" PY \"\n",
    )
    .unwrap();
    fs::write(
        edge_root.join("rules/r1.yml"),
        "id: r1\nlanguage: \"Ts\"\npattern: alpha\n",
    )
    .unwrap();
    fs::write(
        edge_root.join("tests/t1.yml"),
        "id: t1\nlanguage: \" golang \"\nrule: {pattern: alpha}\nvalid: ['func f() { other() }']\ninvalid: ['func f() { alpha() }']\n",
    )
    .unwrap();
    let (edge_scan_code, edge_scan_out, edge_scan_err) = run_scan(edge_root);
    assert_eq!(edge_scan_code, 0, "{edge_scan_out}{edge_scan_err}");
    assert!(
        edge_scan_out.contains("[scan] rule=r1 lang=typescript matches=0 files=0"),
        "zero-file scan unexpected: {edge_scan_out}"
    );
    let edge_test = tg()
        .current_dir(edge_root)
        .arg("test")
        .env("TG_SIDECAR_PYTHON", repo_python())
        .output()
        .unwrap();
    assert_eq!(
        edge_test.status.code(),
        Some(0),
        "{}{}",
        String::from_utf8_lossy(&edge_test.stdout),
        String::from_utf8_lossy(&edge_test.stderr)
    );
    fs::write(
        edge_root.join("tests/t1.yml"),
        "id: t1\nlanguage: cobol\nrule: {pattern: alpha}\ninvalid: ['alpha']\n",
    )
    .unwrap();
    let bad_case_test = tg()
        .current_dir(edge_root)
        .arg("test")
        .env("TG_SIDECAR_PYTHON", repo_python())
        .output()
        .unwrap();
    assert_ne!(bad_case_test.status.code(), Some(0));
    fs::write(
        edge_root.join("sgconfig.yml"),
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: \"\"\n",
    )
    .unwrap();
    let (empty_code, _, _) = run_scan(edge_root);
    assert_ne!(empty_code, 0, "empty config language must fail closed");
}

#[test]
fn test_c3_f3_resident_worker_reloads_when_external_process_rebuilds_cache() {
    use tensor_grep_rs::backend_ast_workflow::{
        execute_ast_scan_core, AstWorkflowOrchestrator, ResidentAstWorker,
    };

    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir(root.join("rules")).unwrap();
    let cfg = root.join("sgconfig.yml");
    fs::write(&cfg, "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n").unwrap();
    let rule_path = root.join("rules/r1.yml");
    fs::write(&rule_path, "id: rule-a\nlanguage: python\npattern: alpha\n").unwrap();
    fs::write(root.join("sample.py"), "alpha\nbeta\n").unwrap();

    let cfg_str = cfg.to_string_lossy().to_string();
    let mut worker = ResidentAstWorker::new();
    worker.ensure_project(Some(&cfg_str)).unwrap();
    let mut out_a = Vec::new();
    execute_ast_scan_core(
        worker.orchestrator.as_ref().unwrap(),
        worker.data.as_ref().unwrap(),
        &worker.backend,
        &worker.lang_to_files,
        &mut out_a,
    )
    .unwrap();
    let scan_a = String::from_utf8(out_a).unwrap();
    assert!(
        scan_a.contains("rule=rule-a"),
        "expected initial rule-a scan, got: {scan_a}"
    );

    // Modify the rule file (keeping sgconfig.yml completely unchanged) and rebuild the
    // authenticated cache via a separate orchestrator (simulating another process).
    std::thread::sleep(std::time::Duration::from_millis(50));
    fs::write(&rule_path, "id: rule-b\nlanguage: python\npattern: beta\n").unwrap();
    let other_orch = AstWorkflowOrchestrator::new(Some(&cfg_str)).unwrap();
    let rebuilt = other_orch.load_project_data().unwrap();
    assert_eq!(rebuilt.rule_specs[0].id, "rule-b");

    // Resident worker calls ensure_project with unchanged config: load_cache hits the
    // newly rebuilt cache and MUST refresh in-memory data from rule-a to rule-b!
    worker.ensure_project(Some(&cfg_str)).unwrap();
    let mut out_b = Vec::new();
    execute_ast_scan_core(
        worker.orchestrator.as_ref().unwrap(),
        worker.data.as_ref().unwrap(),
        &worker.backend,
        &worker.lang_to_files,
        &mut out_b,
    )
    .unwrap();
    let scan_b = String::from_utf8(out_b).unwrap();
    assert!(
        scan_b.contains("rule=rule-b") && !scan_b.contains("rule=rule-a"),
        "resident worker must refresh when external process updates cache: {scan_b}"
    );
}

#[test]
fn test_c3_f9_discover_tests_fails_closed_on_non_json_yaml_key_without_writing_cache() {
    use tensor_grep_rs::backend_ast_workflow::AstWorkflowOrchestrator;

    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir(root.join("rules")).unwrap();
    fs::create_dir(root.join("tests")).unwrap();
    let cfg = root.join("sgconfig.yml");
    fs::write(
        &cfg,
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        root.join("rules/r1.yml"),
        "id: r1\nlanguage: python\npattern: alpha\n",
    )
    .unwrap();
    fs::write(
        root.join("tests/bad_key.yml"),
        "id: t1\nruleId: r1\n? [non, string]\n: ignored\ninvalid:\n  - alpha\n",
    )
    .unwrap();

    let cfg_str = cfg.to_string_lossy().to_string();
    let orch = AstWorkflowOrchestrator::new(Some(&cfg_str)).unwrap();
    let err = orch
        .load_project_data()
        .expect_err("non-JSON-representable YAML test case must fail closed");
    assert!(
        err.to_string()
            .contains("failed to convert YAML test case to JSON"),
        "unexpected error: {err:#}"
    );
    assert!(
        !orch.get_cache_file().exists(),
        "partial project cache must not be written when test conversion fails"
    );
}

#[test]
fn test_c3_f9_native_empty_rule_ids_and_yaml_discovery_refuse_post_enumeration_parent_swap() {
    use tensor_grep_rs::backend_ast_workflow::{execute_ast_test_core, AstWorkflowOrchestrator};

    let dir = tempdir().unwrap();
    let outside = dir.path().join("outside");
    fs::create_dir(&outside).unwrap();
    fs::write(
        outside.join("empty.yml"),
        "id: escaped-empty\nlanguage: python\npattern: \"\"\n",
    )
    .unwrap();

    let repo = dir.path().join("repo");
    fs::create_dir_all(repo.join("rules")).unwrap();
    fs::create_dir_all(repo.join("tests")).unwrap();
    let cfg = repo.join("sgconfig.yml");
    fs::write(
        &cfg,
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        repo.join("rules/empty.yml"),
        "id: local-empty\nlanguage: python\npattern: \"\"\n",
    )
    .unwrap();
    fs::write(
        repo.join("tests/t1.yml"),
        "id: t1\nruleId: escaped-empty\ninvalid:\n  - alpha\n",
    )
    .unwrap();

    let cfg_str = cfg.to_string_lossy().to_string();
    let orch = AstWorkflowOrchestrator::new(Some(&cfg_str)).unwrap();
    let data = orch.load_project_data().unwrap();

    // Swap `repo/rules` AFTER discovery with a symlink or Windows NTFS junction to `outside`.
    let rules_dir = repo.join("rules");
    fs::remove_dir_all(&rules_dir).unwrap();
    #[cfg(unix)]
    let swapped = std::os::unix::fs::symlink(&outside, &rules_dir).is_ok();
    #[cfg(windows)]
    let swapped = std::process::Command::new("cmd")
        .args([
            "/c",
            "mklink",
            "/J",
            &rules_dir.to_string_lossy(),
            &outside.to_string_lossy(),
        ])
        .output()
        .is_ok_and(|o| o.status.success());
    if !swapped {
        return;
    }

    let backend = tensor_grep_rs::backend_ast::AstBackend::new();
    let mut out = Vec::new();
    let err = execute_ast_test_core(&orch, &data, &backend, &mut out)
        .expect_err("execute_ast_test_core / empty_rule_ids must refuse swapped parent junction");
    let msg = format!("{err:#}");
    assert!(
        msg.contains("symlink") || msg.contains("junction") || msg.contains("Refusing"),
        "unexpected error: {msg}"
    );

    // Cleanup junction cleanly on Windows before tempdir drop.
    #[cfg(windows)]
    let _ = std::process::Command::new("cmd")
        .args(["/c", "rmdir", &rules_dir.to_string_lossy()])
        .output();
}

fn overwrite_preserving_dir_with_mtime(
    path: &Path,
    contents: &str,
    modified: std::time::SystemTime,
) {
    use std::io::Write;
    let mut file = fs::OpenOptions::new()
        .write(true)
        .truncate(true)
        .open(path)
        .unwrap();
    file.write_all(contents.as_bytes()).unwrap();
    file.flush().unwrap();
    file.set_modified(modified).unwrap();
}

fn canonicalize_json_for_test(value: serde_json::Value) -> serde_json::Value {
    match value {
        serde_json::Value::Object(map) => {
            let mut sorted = std::collections::BTreeMap::new();
            for (k, v) in map {
                sorted.insert(k, canonicalize_json_for_test(v));
            }
            let mut out = serde_json::Map::new();
            for (k, v) in sorted {
                out.insert(k, v);
            }
            serde_json::Value::Object(out)
        }
        serde_json::Value::Array(items) => {
            serde_json::Value::Array(items.into_iter().map(canonicalize_json_for_test).collect())
        }
        other => other,
    }
}

fn sign_cache_json_for_test(root: &Path, mut payload: serde_json::Value) -> Vec<u8> {
    use hmac::{Hmac, Mac};
    use sha2::Sha256;

    if let Some(obj) = payload.as_object_mut() {
        obj.remove("cache_mac_hex");
    }
    let canonical = canonicalize_json_for_test(payload.clone());
    let canonical_bytes = serde_json::to_vec(&canonical).unwrap();
    let canonical_root = fs::canonicalize(root).unwrap();
    let mac_key = tensor_grep_rs::machine_key::derive_domain_mac_key(
        &canonical_root,
        b"ast-project-cache-v6",
    )
    .unwrap();
    let mut mac = Hmac::<Sha256>::new_from_slice(&mac_key).unwrap();
    mac.update(&canonical_bytes);
    let tag = mac.finalize().into_bytes();
    let mut mac_hex = String::with_capacity(64);
    for b in tag {
        use std::fmt::Write as _;
        let _ = write!(&mut mac_hex, "{b:02x}");
    }
    payload.as_object_mut().unwrap().insert(
        "cache_mac_hex".to_string(),
        serde_json::Value::String(mac_hex),
    );
    serde_json::to_vec_pretty(&payload).unwrap()
}

#[test]
fn test_ast_cache_invalidates_rule_modified_with_older_or_same_mtime() {
    use tensor_grep_rs::backend_ast_workflow::AstWorkflowOrchestrator;

    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir(root.join("rules")).unwrap();
    fs::create_dir(root.join("tests")).unwrap();
    let cfg = root.join("sgconfig.yml");
    fs::write(&cfg, "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n").unwrap();
    let rule_path = root.join("rules/rule1.yml");
    fs::write(
        &rule_path,
        "id: rule1\nlanguage: python\npattern: 'alpha(1)'\n",
    )
    .unwrap();
    fs::write(root.join("src.py"), "alpha(1)\nbeta(2)\nbeta(2)\n").unwrap();

    // Two scans warm steady-state cache so tree_dirs mtimes match disk.
    for _ in 0..2 {
        let (code, stdout, stderr) = run_scan(root);
        assert_eq!(code, 0, "warm scan failed: {stdout}{stderr}");
        assert!(
            stdout.contains("matches=1 files=1"),
            "expected alpha(1) match: {stdout}"
        );
    }
    let orch = AstWorkflowOrchestrator::new(Some(cfg.to_str().unwrap())).unwrap();
    assert!(
        orch.load_cache().unwrap().is_some(),
        "warmed cache should hit"
    );

    // 1. Replace rule content with `beta(2)` and set an OLDER mtime without changing dir mtime.
    let orig_mtime = fs::metadata(&rule_path).unwrap().modified().unwrap();
    let older_mtime = orig_mtime - Duration::from_secs(60);
    overwrite_preserving_dir_with_mtime(
        &rule_path,
        "id: rule1\nlanguage: python\npattern: 'beta(2)'\n",
        older_mtime,
    );
    assert!(
        orch.load_cache().unwrap().is_none(),
        "rule modified with older mtime must invalidate cache"
    );

    let (code2, stdout2, stderr2) = run_scan(root);
    assert_eq!(
        code2, 0,
        "scan after older-mtime edit failed: {stdout2}{stderr2}"
    );
    assert!(
        stdout2.contains("matches=2 files=1"),
        "scan after older-mtime rule edit must find beta(2) (2 matches): {stdout2}"
    );
    assert!(
        orch.load_cache().unwrap().is_some(),
        "rebuilt cache should hit"
    );

    // 2. Replace rule content back to `alpha(1)` with the EXACT SAME mtime.
    let current_mtime = fs::metadata(&rule_path).unwrap().modified().unwrap();
    overwrite_preserving_dir_with_mtime(
        &rule_path,
        "id: rule1\nlanguage: python\npattern: 'alpha(1)'\n",
        current_mtime,
    );
    assert!(
        orch.load_cache().unwrap().is_none(),
        "rule modified with identical mtime must invalidate cache"
    );

    let (code3, stdout3, stderr3) = run_scan(root);
    assert_eq!(
        code3, 0,
        "scan after same-mtime edit failed: {stdout3}{stderr3}"
    );
    assert!(
        stdout3.contains("matches=1 files=1"),
        "scan after same-mtime rule edit must find alpha(1) (1 match): {stdout3}"
    );
}

#[test]
fn test_ast_cache_invalidates_test_file_modified_with_older_mtime() {
    use tensor_grep_rs::backend_ast_workflow::AstWorkflowOrchestrator;

    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir(root.join("rules")).unwrap();
    fs::create_dir(root.join("tests")).unwrap();
    let cfg = root.join("sgconfig.yml");
    fs::write(
        &cfg,
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        root.join("rules/rule1.yml"),
        "id: rule1\nlanguage: python\npattern: 'alpha(1)'\n",
    )
    .unwrap();
    let test_path = root.join("tests/test1.yml");
    fs::write(
        &test_path,
        "id: test1\nruleId: rule1\nvalid:\n  - 'ok()'\ninvalid:\n  - 'alpha(1)'\n",
    )
    .unwrap();
    fs::write(root.join("src.py"), "alpha(1)\n").unwrap();

    let run_test = || -> (i32, String, String) {
        let out = tg()
            .current_dir(root)
            .arg("test")
            .env("TG_SIDECAR_PYTHON", repo_python())
            .output()
            .unwrap();
        (
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stdout).to_string(),
            String::from_utf8_lossy(&out.stderr).to_string(),
        )
    };

    for _ in 0..2 {
        let (code, stdout, stderr) = run_scan(root);
        assert_eq!(code, 0, "warm scan failed: {stdout}{stderr}");
    }
    let (tcode, tout, terr) = run_test();
    assert_eq!(tcode, 0, "initial test failed: {tout}{terr}");

    // Re-warm after tg test (which creates/removes .tg_test_session_* in root_dir).
    let orch = AstWorkflowOrchestrator::new(Some(cfg.to_str().unwrap())).unwrap();
    orch.load_project_data().unwrap();
    assert!(
        orch.load_cache().unwrap().is_some(),
        "warmed cache should hit"
    );

    // Replace test file with failing expectation and set an OLDER mtime.
    let orig_mtime = fs::metadata(&test_path).unwrap().modified().unwrap();
    let older_mtime = orig_mtime - Duration::from_secs(60);
    overwrite_preserving_dir_with_mtime(
        &test_path,
        "id: test1\nruleId: rule1\nvalid:\n  - 'alpha(1)'\n",
        older_mtime,
    );
    assert!(
        orch.load_cache().unwrap().is_none(),
        "test file modified with older mtime must invalidate cache"
    );

    let (code_after, stdout_after, stderr_after) = run_test();
    assert_ne!(
        code_after, 0,
        "tg test must reload updated test file and fail: {stdout_after}{stderr_after}"
    );
}

#[test]
fn test_ast_cache_rejects_legacy_v3_timestamp_only_schema() {
    use tensor_grep_rs::backend_ast_workflow::AstWorkflowOrchestrator;

    let dir = tempdir().unwrap();
    let root = dir.path();
    setup_mock_project(root);
    let cfg = root.join("sgconfig.yml");
    let orch = AstWorkflowOrchestrator::new(Some(cfg.to_str().unwrap())).unwrap();
    // Call twice so `.tg_cache/ast` creation on first run doesn't leave root_dir mtime stale.
    orch.load_project_data().unwrap();
    orch.load_project_data().unwrap();
    assert!(
        orch.load_cache().unwrap().is_some(),
        "pre-tamper cache must hit"
    );

    let cache_file = orch.get_cache_file();
    let mut payload: serde_json::Value =
        serde_json::from_slice(&fs::read(&cache_file).unwrap()).unwrap();
    payload["cache_schema_version"] = serde_json::json!(3);
    if let Some(vm) = payload
        .get_mut("validation_metadata")
        .and_then(|v| v.as_object_mut())
    {
        vm.remove("rule_file_sha256");
        vm.remove("test_file_sha256");
    }
    fs::write(&cache_file, sign_cache_json_for_test(root, payload)).unwrap();

    assert!(
        orch.load_cache().unwrap().is_none(),
        "HMAC-signed legacy v3 timestamp-only cache without digests must be rejected"
    );
}

#[test]
fn test_ast_cache_hits_when_rules_and_tests_unchanged() {
    use tensor_grep_rs::backend_ast_workflow::AstWorkflowOrchestrator;

    let dir = tempdir().unwrap();
    let root = dir.path();
    setup_mock_project(root);
    let cfg = root.join("sgconfig.yml");

    for _ in 0..2 {
        let (code, stdout, stderr) = run_scan(root);
        assert_eq!(code, 0, "warm scan failed: {stdout}{stderr}");
    }
    let orch = AstWorkflowOrchestrator::new(Some(cfg.to_str().unwrap())).unwrap();
    assert!(
        orch.load_cache().unwrap().is_some(),
        "unmodified rules and tests must hit cache"
    );

    let cache_file = orch.get_cache_file();
    let mtime1 = fs::metadata(&cache_file).unwrap().modified().unwrap();
    sleep(Duration::from_millis(100));
    let (code, stdout, stderr) = run_scan(root);
    assert_eq!(code, 0, "cached scan failed: {stdout}{stderr}");
    let mtime2 = fs::metadata(&cache_file).unwrap().modified().unwrap();
    assert_eq!(mtime1, mtime2, "unchanged project must reuse cache file");
}

fn restore_dir_mtime_for_test(dir: &Path, modified: std::time::SystemTime) {
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_FLAG_BACKUP_SEMANTICS: u32 = 0x0200_0000;
        const FILE_WRITE_ATTRIBUTES: u32 = 0x0100;
        let handle = fs::OpenOptions::new()
            .access_mode(FILE_WRITE_ATTRIBUTES)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
            .open(dir)
            .unwrap();
        handle.set_modified(modified).unwrap();
    }
    #[cfg(not(windows))]
    {
        fs::File::open(dir).unwrap().set_modified(modified).unwrap();
    }
}

#[test]
fn test_ast_cache_invalidates_added_rule_and_test_with_restored_dir_mtime() {
    use tensor_grep_rs::backend_ast_workflow::AstWorkflowOrchestrator;

    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir(root.join("rules")).unwrap();
    fs::create_dir(root.join("tests")).unwrap();
    let cfg = root.join("sgconfig.yml");
    fs::write(
        &cfg,
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        root.join("rules/r1.yml"),
        "id: r1\nlanguage: python\npattern: 'alpha(1)'\n",
    )
    .unwrap();
    fs::write(
        root.join("tests/t1.yml"),
        "id: t1\nruleId: r1\ninvalid:\n  - 'alpha(1)'\n",
    )
    .unwrap();
    fs::write(root.join("src.py"), "alpha(1)\nbeta(2)\n").unwrap();

    // Warm v4 cache to steady state.
    for _ in 0..2 {
        let (code, stdout, stderr) = run_scan(root);
        assert_eq!(code, 0, "warm scan failed: {stdout}{stderr}");
        assert!(stdout.contains("rule=r1"), "expected r1: {stdout}");
    }
    let orch = AstWorkflowOrchestrator::new(Some(cfg.to_str().unwrap())).unwrap();
    assert!(
        orch.load_cache().unwrap().is_some(),
        "warmed cache should hit"
    );

    // Add rules/r2.yml and restore rules/ directory mtime.
    let rules_dir = root.join("rules");
    let orig_rules_mtime = fs::metadata(&rules_dir).unwrap().modified().unwrap();
    fs::write(
        rules_dir.join("r2.yml"),
        "id: r2\nlanguage: python\npattern: 'beta(2)'\n",
    )
    .unwrap();
    restore_dir_mtime_for_test(&rules_dir, orig_rules_mtime);

    assert!(
        orch.load_cache().unwrap().is_none(),
        "added rule YAML with restored directory mtime must invalidate cache"
    );
    let (code_after_rule, out_after_rule, err_after_rule) = run_scan(root);
    assert_eq!(
        code_after_rule, 0,
        "scan after added rule failed: {out_after_rule}{err_after_rule}"
    );
    assert!(
        out_after_rule.contains("rule=r2"),
        "scan after cache invalidation must discover r2.yml: {out_after_rule}"
    );
    assert!(
        orch.load_cache().unwrap().is_some(),
        "rebuilt cache should hit"
    );

    // Add tests/t2.yml (failing test) and restore tests/ directory mtime.
    let tests_dir = root.join("tests");
    let orig_tests_mtime = fs::metadata(&tests_dir).unwrap().modified().unwrap();
    fs::write(
        tests_dir.join("t2.yml"),
        "id: t2\nruleId: r2\nvalid:\n  - 'beta(2)'\n",
    )
    .unwrap();
    restore_dir_mtime_for_test(&tests_dir, orig_tests_mtime);

    assert!(
        orch.load_cache().unwrap().is_none(),
        "added test YAML with restored directory mtime must invalidate cache"
    );
    let test_out = tg()
        .current_dir(root)
        .arg("test")
        .env("TG_SIDECAR_PYTHON", repo_python())
        .output()
        .unwrap();
    assert_ne!(
        test_out.status.code(),
        Some(0),
        "tg test must discover newly added failing test t2.yml: {}{}",
        String::from_utf8_lossy(&test_out.stdout),
        String::from_utf8_lossy(&test_out.stderr)
    );
}

#[test]
fn test_ast_cache_refuses_in_root_symlink_rule_matching_digest_and_mtime() {
    use tensor_grep_rs::backend_ast_workflow::AstWorkflowOrchestrator;

    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir_all(root.join("rules/real_sub")).unwrap();
    let cfg = root.join("sgconfig.yml");
    fs::write(&cfg, "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n").unwrap();
    let rule_content = "id: r1\nlanguage: python\npattern: 'alpha(1)'\n";
    let real_rule = root.join("rules/real_sub/r1.yml");
    fs::write(&real_rule, rule_content).unwrap();
    let target_rule = root.join("rules/target.yml");
    fs::write(&target_rule, rule_content).unwrap();
    let real_mtime = fs::metadata(&real_rule).unwrap().modified().unwrap();
    fs::OpenOptions::new()
        .write(true)
        .open(&target_rule)
        .unwrap()
        .set_modified(real_mtime)
        .unwrap();
    fs::write(root.join("src.py"), "alpha(1)\n").unwrap();

    // Warm cache with real file at rules/real_sub/r1.yml.
    let orch = AstWorkflowOrchestrator::new(Some(cfg.to_str().unwrap())).unwrap();
    orch.load_project_data().unwrap();
    orch.load_project_data().unwrap();
    assert!(
        orch.load_cache().unwrap().is_some(),
        "warmed cache should hit before symlink swap"
    );

    // Replace rules/real_sub/r1.yml with an in-root symlink to rules/target.yml (identical content + mtime).
    let real_sub_dir = root.join("rules/real_sub");
    let orig_real_sub_mtime = fs::metadata(&real_sub_dir).unwrap().modified().unwrap();
    fs::remove_file(&real_rule).unwrap();
    #[cfg(unix)]
    let symlinked = std::os::unix::fs::symlink(&target_rule, &real_rule).is_ok();
    #[cfg(windows)]
    let symlinked = match std::os::windows::fs::symlink_file(&target_rule, &real_rule) {
        Ok(()) => true,
        Err(err) if err.raw_os_error() == Some(1314) => false,
        Err(err) => panic!("unexpected symlink error: {err}"),
    };

    if symlinked {
        restore_dir_mtime_for_test(&real_sub_dir, orig_real_sub_mtime);
        assert!(
            orch.load_cache().unwrap().is_none(),
            "in-root symlinked rule file with matching content/mtime must be refused by load_cache"
        );
        return;
    }

    // Windows without Developer Mode symlink privilege: test in-root directory junction.
    let dir2 = tempdir().unwrap();
    let root2 = dir2.path();
    fs::create_dir_all(root2.join("rules/sub")).unwrap();
    fs::create_dir_all(root2.join("rules/other_sub")).unwrap();
    let cfg2 = root2.join("sgconfig.yml");
    fs::write(&cfg2, "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n").unwrap();
    let sub_rule = root2.join("rules/sub/r1.yml");
    let other_rule = root2.join("rules/other_sub/r1.yml");
    fs::write(&sub_rule, rule_content).unwrap();
    fs::write(&other_rule, rule_content).unwrap();
    let sub_mtime = fs::metadata(&sub_rule).unwrap().modified().unwrap();
    fs::OpenOptions::new()
        .write(true)
        .open(&other_rule)
        .unwrap()
        .set_modified(sub_mtime)
        .unwrap();
    fs::write(root2.join("src.py"), "alpha(1)\n").unwrap();

    let orch2 = AstWorkflowOrchestrator::new(Some(cfg2.to_str().unwrap())).unwrap();
    orch2.load_project_data().unwrap();
    orch2.load_project_data().unwrap();
    assert!(
        orch2.load_cache().unwrap().is_some(),
        "warmed cache should hit before junction swap"
    );

    let rules_dir2 = root2.join("rules");
    let orig_rules2_mtime = fs::metadata(&rules_dir2).unwrap().modified().unwrap();
    let sub_dir = root2.join("rules/sub");
    fs::remove_dir_all(&sub_dir).unwrap();
    #[cfg(windows)]
    let junctioned = std::process::Command::new("cmd")
        .args([
            "/c",
            "mklink",
            "/J",
            &sub_dir.to_string_lossy(),
            &root2.join("rules/other_sub").to_string_lossy(),
        ])
        .output()
        .is_ok_and(|o| o.status.success());
    #[cfg(not(windows))]
    let junctioned = false;

    if junctioned {
        restore_dir_mtime_for_test(&rules_dir2, orig_rules2_mtime);
        let loaded = orch2.load_cache().unwrap();
        #[cfg(windows)]
        let _ = std::process::Command::new("cmd")
            .args(["/c", "rmdir", &sub_dir.to_string_lossy()])
            .output();
        assert!(
            loaded.is_none(),
            "in-root junction rule dir with matching content/mtime must be refused by load_cache"
        );
    }
}
