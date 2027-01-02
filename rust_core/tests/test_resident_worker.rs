use std::fs;
use std::path::Path;
use std::process::{Child, Command};
use std::thread::sleep;
use std::time::Duration;
use tempfile::tempdir;

fn tg() -> Command {
    Command::new(env!("CARGO_BIN_EXE_tg"))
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

struct WorkerHandle {
    child: Child,
}

impl Drop for WorkerHandle {
    fn drop(&mut self) {
        let _ = self.child.kill();
    }
}

fn start_worker(dir: &Path, port: u16) -> WorkerHandle {
    let child = tg()
        .current_dir(dir)
        .arg("worker")
        .arg("--port")
        .arg(port.to_string())
        .spawn()
        .expect("failed to spawn worker");

    // Wait for worker to start and port file to appear
    let port_file = dir.join(".tg_cache").join("ast").join("worker_port.txt");
    for _ in 0..50 {
        if port_file.exists() {
            break;
        }
        sleep(Duration::from_millis(100));
    }

    WorkerHandle { child }
}

#[test]
fn test_resident_worker_scan_and_test() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    let _worker = start_worker(dir.path(), 12345);

    // Run scan via resident worker
    let output = tg()
        .current_dir(dir.path())
        .arg("scan")
        .env("TG_RESIDENT_AST", "1")
        .output()
        .unwrap();

    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("[scan] rule=rule1 lang=python matches=1 files=1"));
    assert!(stdout.contains("Scan completed"));

    // Run test via resident worker
    let output = tg()
        .current_dir(dir.path())
        .arg("test")
        .env("TG_RESIDENT_AST", "1")
        .output()
        .unwrap();

    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("All tests passed. cases=1"));
}

#[test]
fn test_resident_worker_invalidation() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    let _worker = start_worker(dir.path(), 12346);

    // Warm up
    tg().current_dir(dir.path())
        .arg("scan")
        .env("TG_RESIDENT_AST", "1")
        .output()
        .unwrap();

    // Modify rule
    sleep(Duration::from_millis(1100));
    fs::write(
        dir.path().join("rules").join("rule1.yml"),
        "id: rule1\nlanguage: python\nrule:\n  pattern: 'y = 2'\n",
    )
    .unwrap();

    // Run scan, should see new pattern
    let output = tg()
        .current_dir(dir.path())
        .arg("scan")
        .env("TG_RESIDENT_AST", "1")
        .output()
        .unwrap();

    let stdout = String::from_utf8_lossy(&output.stdout);
    // Since we changed pattern to 'y = 2' and src.py has 'x = 1', it should be 0 matches
    assert!(stdout.contains("matches=0"));
}

#[test]
fn test_resident_worker_stop() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    let mut worker = start_worker(dir.path(), 12347);

    let output = tg()
        .current_dir(dir.path())
        .arg("worker")
        .arg("--stop")
        .output()
        .unwrap();

    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).contains("Stopped resident worker"));

    // Check if process exited
    sleep(Duration::from_millis(500));
    assert!(worker.child.try_wait().unwrap().is_some());
}

#[test]
fn test_resident_worker_duplicate_start() {
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());

    // Start first worker
    let _worker1 = start_worker(dir.path(), 12350);

    // Try to start second worker on different port
    let output = tg()
        .current_dir(dir.path())
        .arg("worker")
        .arg("--port")
        .arg("12351")
        .output()
        .unwrap();

    assert!(!output.status.success());
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("A resident AST worker is already running"));
}

fn endpoint(dir: &Path) -> serde_json::Value {
    let bytes = fs::read(dir.join(".tg_cache/ast/worker_port.txt")).unwrap();
    serde_json::from_slice(&bytes).unwrap()
}

#[test]
fn a_reply_from_a_worker_of_another_version_is_not_used() {
    use std::io::{BufRead, BufReader, Write};
    for version in ["", r#","version":"0.0.0""#] {
        for command in ["scan", "test"] {
            let dir = tempdir().unwrap();
            setup_mock_project(dir.path());
            let listener = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
            let cache = dir.path().join(".tg_cache").join("ast");
            fs::create_dir_all(&cache).unwrap();
            let metadata = serde_json::json!({
                "port": listener.local_addr().unwrap().port(),
                "token": "t",
                "pid": std::process::id(),
                "repo_root": fs::canonicalize(dir.path()).unwrap(),
            });
            fs::write(cache.join("worker_port.txt"), metadata.to_string()).unwrap();
            let fake = std::thread::spawn(move || {
                let (mut stream, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(stream.try_clone().unwrap())
                    .read_line(&mut line)
                    .unwrap();
                writeln!(stream, r#"{{"success":true,"body_len":5{version}}}"#).unwrap();
                writeln!(stream, "FAKE").unwrap();
            });
            let output = tg()
                .current_dir(dir.path())
                .env("TG_RESIDENT_AST", "1")
                .arg(command)
                .output()
                .unwrap();
            fake.join().unwrap();
            let out = String::from_utf8_lossy(&output.stdout);
            assert!(output.status.success(), "{command} {version}\n{out}");
            assert!(!out.contains("FAKE"), "{command} {version}\n{out}");
            assert!(!out.is_empty(), "{command} {version}");
        }
    }
}

#[test]
fn the_worker_runs_nothing_for_a_client_of_another_version() {
    use std::io::{Read, Write};
    let dir = tempdir().unwrap();
    setup_mock_project(dir.path());
    let mut worker = start_worker(dir.path(), 0);
    let metadata = endpoint(dir.path());
    let token = metadata["token"].as_str().unwrap();
    let ask = |request: serde_json::Value| {
        let port = metadata["port"].as_u64().unwrap() as u16;
        let mut stream = std::net::TcpStream::connect(("127.0.0.1", port)).unwrap();
        writeln!(stream, "{request}").unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).unwrap();
        reply
    };
    for version in [None, Some("0.0.0")] {
        for command in ["scan", "test", "context"] {
            let reply = ask(serde_json::json!({
                "token": token,
                "version": version,
                "request": {"command": command, "args": {"path": ".", "query": "x"}},
            }));
            assert!(reply.contains(r#""success":false"#), "{command}\n{reply}");
            assert_eq!(reply.trim().lines().count(), 1, "{command}\n{reply}");
        }
    }
    // An older client can still stop it, and can still read the answer.
    let reply = ask(serde_json::json!({"token": token, "request": {"command": "stop"}}));
    assert!(reply.starts_with("{\"success\":true}\n"), "{reply}");
    sleep(Duration::from_millis(500));
    assert!(worker.child.try_wait().unwrap().is_some());
}
