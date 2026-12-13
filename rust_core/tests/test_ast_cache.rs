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
