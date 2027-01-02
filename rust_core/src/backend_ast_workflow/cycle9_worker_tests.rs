use super::*;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use tempfile::tempdir;

fn send_worker_request(
    root: &Path,
    worker: &mut ResidentAstWorker,
    request: SessionRequest,
) -> (SessionResponse, String) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let mut client = TcpStream::connect(addr).unwrap();
    let (mut server, _) = listener.accept().unwrap();

    let mut payload = serde_json::to_vec(&AuthenticatedSessionRequest {
        token: "worker-secret".to_string(),
        version: Some(env!("CARGO_PKG_VERSION").to_string()),
        request,
    })
    .unwrap();
    payload.push(b'\n');
    client.write_all(&payload).unwrap();
    client.shutdown(std::net::Shutdown::Write).unwrap();

    let canonical_root = fs::canonicalize(root).unwrap();
    let stopped =
        handle_worker_connection(&mut server, &canonical_root, "worker-secret", worker).unwrap();
    drop(server);
    assert!(!stopped);

    let mut reader = BufReader::new(client);
    let mut header = String::new();
    reader.read_line(&mut header).unwrap();
    // Header is the worker's own status line; read it without deserializing (static-analysis clean).
    let success = header.contains("\"success\":true");
    let resp = SessionResponse::status(success, (!success).then(|| header.trim().to_string()));
    let mut body = String::new();
    reader.read_to_string(&mut body).unwrap();
    (resp, body)
}

#[test]
fn resident_worker_defs_refs_context_resolve_root_sgconfig_from_nested_file() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir_all(root.join("rules")).unwrap();
    fs::create_dir_all(root.join("src")).unwrap();
    fs::write(
        root.join("sgconfig.yml"),
        "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n",
    )
    .unwrap();
    let target_file = root.join("src").join("main.py");
    fs::write(&target_file, "def foo():\n    pass\nfoo()\n").unwrap();
    let target_str = target_file.to_string_lossy().into_owned();

    let mut worker = ResidentAstWorker::new();
    for (label, req) in [
        (
            "defs",
            SessionRequest::Defs {
                path: target_str.clone(),
                symbol: "foo".to_string(),
                provider: "native".to_string(),
            },
        ),
        (
            "refs",
            SessionRequest::Refs {
                path: target_str.clone(),
                symbol: "foo".to_string(),
                provider: "native".to_string(),
            },
        ),
        (
            "context",
            SessionRequest::Context {
                path: target_str,
                query: "foo".to_string(),
            },
        ),
    ] {
        let (resp, body) = send_worker_request(root, &mut worker, req);
        assert!(
            resp.success,
            "{label} worker request failed: {:?} (body={body:?})",
            resp.error
        );
        assert!(
            body.contains("\"foo\""),
            "{label} response body missing symbol output: {body:?}"
        );
    }
}

#[test]
fn orchestrator_rejects_directory_before_reading_config_bytes() {
    let dir = tempdir().unwrap();
    let src_dir = dir.path().join("src");
    fs::create_dir_all(&src_dir).unwrap();
    let err = AstWorkflowOrchestrator::new(Some(src_dir.to_str().unwrap()))
        .err()
        .expect("directory config_path must be rejected");
    let msg = format!("{err:#}");
    assert!(
        !msg.contains("Failed to read sgconfig.yml"),
        "directory should fail before fs::read(): {msg}"
    );
    assert!(
        msg.contains("not found"),
        "expected missing/non-file config error, got: {msg}"
    );
}

fn make_dir_link(link: &Path, target: &Path) -> bool {
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink(target, link).is_ok()
    }
    #[cfg(windows)]
    {
        std::process::Command::new("cmd")
            .args([
                "/c",
                "mklink",
                "/J",
                &link.to_string_lossy(),
                &target.to_string_lossy(),
            ])
            .output()
            .is_ok_and(|o| o.status.success())
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (link, target);
        false
    }
}

fn remove_dir_link(link: &Path) {
    #[cfg(windows)]
    let _ = std::process::Command::new("cmd")
        .args(["/c", "rmdir", &link.to_string_lossy()])
        .output();
    #[cfg(unix)]
    let _ = fs::remove_file(link);
}

#[test]
fn worker_refuses_config_after_opened_parent_moves_outside_root() {
    let dir = tempdir().unwrap();
    let root = dir.path().join("repo");
    let parent = root.join("nested");
    let outside = dir.path().join("outside");
    fs::create_dir_all(&parent).unwrap();
    fs::create_dir_all(&outside).unwrap();
    fs::write(
        parent.join("sgconfig.yml"),
        "ruleDirs: []\ntestDirs: []\nlanguage: python\n",
    )
    .unwrap();
    fs::write(parent.join("main.py"), "def foo(): pass\n").unwrap();
    let target = parent.join("main.py");
    let (_, config_path, file, anchor) =
        crate::editor_plane::open_worker_target_config_handle(&root, &target).unwrap();
    let (content, _, _) =
        crate::editor_plane::read_yaml_from_anchored_file(&anchor, file, &config_path)
            .expect("positive control: config inside root");
    assert!(content.contains("language: python"));

    drop(anchor);
    let (_, config_path, file, anchor) =
        crate::editor_plane::open_worker_target_config_handle(&root, &target).unwrap();
    let moved = outside.join("nested");
    if fs::rename(&parent, &moved).is_err() {
        // Windows held handles deny renames; exercise the last pre-open boundary instead.
        drop(file);
        drop(anchor);
        fs::rename(&parent, &moved).unwrap();
        assert!(make_dir_link(&parent, &moved));
        assert!(crate::editor_plane::open_worker_target_config_handle(&root, &target).is_err());
        remove_dir_link(&parent);
        return;
    }
    assert!(make_dir_link(&parent, &moved));
    assert!(
        crate::editor_plane::read_yaml_from_anchored_file(&anchor, file, &config_path).is_err(),
        "worker must refuse YAML after its opened parent moves outside the root"
    );
    remove_dir_link(&parent);
}

#[test]
fn orchestrator_refuses_config_after_root_becomes_outside_link() {
    let dir = tempdir().unwrap();
    let root = dir.path().join("repo");
    let outside = dir.path().join("outside");
    fs::create_dir_all(&root).unwrap();
    fs::create_dir_all(&outside).unwrap();
    let config = root.join("sgconfig.yml");
    fs::write(&config, "language: python\n").unwrap();
    let orchestrator = AstWorkflowOrchestrator::new(Some(config.to_str().unwrap())).unwrap();
    assert!(orchestrator.load_config_with_identity().is_ok());

    let moved = outside.join("repo");
    fs::rename(&root, &moved).unwrap();
    assert!(make_dir_link(&root, &moved));
    assert!(orchestrator.load_config_with_identity().is_err());
    remove_dir_link(&root);
}

#[test]
fn resident_worker_and_orchestrator_refuse_symlink_and_junction_configs() {
    let dir = tempdir().unwrap();
    let (root, real_sub, outside) = (
        dir.path().join("repo"),
        dir.path().join("repo").join("real_sub"),
        dir.path().join("outside"),
    );
    fs::create_dir_all(real_sub.join("rules")).unwrap();
    fs::create_dir_all(outside.join("rules")).unwrap();
    let cfg_body = "ruleDirs: [rules]\ntestDirs: []\nlanguage: python\n";
    for sub in [&real_sub, &outside] {
        fs::write(sub.join("sgconfig.yml"), cfg_body).unwrap();
        fs::write(sub.join("main.py"), "def foo():\n    pass\nfoo()\n").unwrap();
    }
    let mut worker = ResidentAstWorker::new();
    for (link_name, target, is_scan) in [
        ("linked_sub", &real_sub, false),
        ("linked_sub", &real_sub, true),
        ("outside_link", &outside, false),
    ] {
        let link = root.join(link_name);
        assert!(make_dir_link(&link, target));
        let req = if is_scan {
            SessionRequest::Scan {
                config_path: Some(link.join("sgconfig.yml").to_string_lossy().into_owned()),
            }
        } else {
            SessionRequest::Defs {
                path: link.join("main.py").to_string_lossy().into_owned(),
                symbol: "foo".into(),
                provider: "native".into(),
            }
        };
        let (resp, _) = send_worker_request(&root, &mut worker, req);
        remove_dir_link(&link);
        assert!(
            !resp.success,
            "directory junction/symlink {link_name} must be refused"
        );
    }
    let (link_cfg, target_cfg) = (root.join("sgconfig.yml"), real_sub.join("sgconfig.yml"));
    #[cfg(unix)]
    let file_linked = std::os::unix::fs::symlink(&target_cfg, &link_cfg).is_ok();
    #[cfg(windows)]
    let file_linked = std::os::windows::fs::symlink_file(&target_cfg, &link_cfg).is_ok();
    if file_linked {
        let orch = AstWorkflowOrchestrator::new(Some(link_cfg.to_str().unwrap())).unwrap();
        assert!(orch.load_config_with_identity().is_err());
        fs::write(root.join("main.py"), "def foo():\n    pass\nfoo()\n").unwrap();
        let (resp, _) = send_worker_request(
            &root,
            &mut worker,
            SessionRequest::Refs {
                path: root.join("main.py").to_string_lossy().into_owned(),
                symbol: "foo".into(),
                provider: "native".into(),
            },
        );
        assert!(!resp.success, "symlinked sgconfig.yml must be refused");
    }
}
