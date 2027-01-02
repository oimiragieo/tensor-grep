use super::*;
use std::cell::RefCell;
use std::rc::Rc;
use tempfile::tempdir;

#[test]
fn scan_core_deduplicates_oversized_files_across_native_and_wrapper_routes() {
    struct SharedLogWriter {
        tag: &'static str,
        pending: String,
        log: Rc<RefCell<String>>,
    }

    impl SharedLogWriter {
        fn new(tag: &'static str, log: Rc<RefCell<String>>) -> Self {
            Self {
                tag,
                pending: String::new(),
                log,
            }
        }
    }

    impl Write for SharedLogWriter {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.pending.push_str(&String::from_utf8_lossy(buf));
            while let Some(newline_pos) = self.pending.find('\n') {
                let line: String = self.pending.drain(..=newline_pos).collect();
                let mut log = self.log.borrow_mut();
                log.push_str(self.tag);
                log.push(':');
                log.push_str(&line);
            }
            Ok(buf.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            if !self.pending.is_empty() {
                let mut log = self.log.borrow_mut();
                log.push_str(self.tag);
                log.push(':');
                log.push_str(&self.pending);
                log.push('\n');
                self.pending.clear();
            }
            Ok(())
        }
    }

    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::create_dir_all(root.join("rules")).unwrap();
    fs::write(
        root.join("sgconfig.yml"),
        "ruleDirs: [rules]\nlanguage: python\n",
    )
    .unwrap();
    fs::write(
        root.join("rules/r_native.yml"),
        "id: r-native\nlanguage: python\nrule:\n  pattern: 'alpha'\n",
    )
    .unwrap();
    fs::write(
        root.join("rules/r_wrapper.yml"),
        "id: r-wrapper\nlanguage: python\nrule:\n  pattern: 'print(123)'\n",
    )
    .unwrap();
    fs::write(root.join("small.py"), "alpha = 1\nprint(123)\n").unwrap();
    let big = root.join("big.py");
    {
        let mut f = fs::File::create(&big).unwrap();
        f.write_all(b"alpha = 2\nprint(123)\n").unwrap();
        f.set_len(crate::backend_ast::MAX_REWRITE_FILE_BYTES + 1)
            .unwrap();
    }

    let orch = AstWorkflowOrchestrator::new_from(None, root).unwrap();
    let data = orch.load_project_data().unwrap();
    assert_eq!(
        data.orchestration_hints["backend_hints"]["r-native"],
        "AstBackend"
    );
    assert_eq!(
        data.orchestration_hints["backend_hints"]["r-wrapper"],
        "AstGrepWrapperBackend"
    );

    let mut lang_to_files: HashMap<String, Vec<PathBuf>> = HashMap::new();
    for path_str in &data.candidate_files {
        let path = PathBuf::from(path_str);
        if file_matches_language(&path, "python") {
            lang_to_files
                .entry("python".to_string())
                .or_default()
                .push(path);
        }
    }

    let log = Rc::new(RefCell::new(String::new()));
    let mut out_writer = SharedLogWriter::new("OUT", Rc::clone(&log));
    let mut err_writer = SharedLogWriter::new("ERR", Rc::clone(&log));
    let backend = AstBackend::new();
    let outcome = execute_ast_scan_core_with_writers(
        &orch,
        &data,
        &backend,
        &lang_to_files,
        &mut out_writer,
        Some(&mut err_writer),
    )
    .unwrap();

    assert!(outcome.success);
    assert_eq!(outcome.oversized_files, 1);
    let recorded = log.borrow();
    let warn_pos = recorded
        .find("ERR:tg: skipped 1 AST source file(s) exceeding 100 MiB size limit")
        .expect("stderr warning must be recorded");
    let summary_pos = recorded
        .find("OUT:Scan completed. rules=2 matched_rules=2 total_matches=2")
        .expect("summary counts must be recorded");
    assert!(
        warn_pos < summary_pos,
        "warning must appear before summary counts:\n{recorded}"
    );
}

#[test]
fn worker_scan_deduplicates_oversized_files_across_native_and_wrapper_routes() {
    let root = tempdir().unwrap();
    fs::create_dir_all(root.path().join("rules")).unwrap();
    let config = root.path().join("sgconfig.yml");
    fs::write(&config, "ruleDirs: [rules]\nlanguage: python\n").unwrap();
    fs::write(
        root.path().join("rules/r_native.yml"),
        "id: r-native\nlanguage: python\nrule:\n  pattern: 'alpha'\n",
    )
    .unwrap();
    fs::write(
        root.path().join("rules/r_wrapper.yml"),
        "id: r-wrapper\nlanguage: python\nrule:\n  pattern: 'print(123)'\n",
    )
    .unwrap();
    fs::write(root.path().join("small.py"), "alpha = 1\nprint(123)\n").unwrap();
    {
        let mut f = fs::File::create(root.path().join("big.py")).unwrap();
        f.write_all(b"alpha = 2\nprint(123)\n").unwrap();
        f.set_len(crate::backend_ast::MAX_REWRITE_FILE_BYTES + 1)
            .unwrap();
    }

    let canonical_root = fs::canonicalize(root.path()).unwrap();
    let listener = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
    let address = listener.local_addr().unwrap();
    let mut client = std::net::TcpStream::connect(address).unwrap();
    let (mut server, _) = listener.accept().unwrap();
    let req = serde_json::to_vec(&AuthenticatedSessionRequest {
        token: "worker-secret".to_string(),
        version: Some(env!("CARGO_PKG_VERSION").to_string()),
        request: SessionRequest::Scan {
            config_path: Some(config.to_string_lossy().into_owned()),
        },
    })
    .unwrap();
    let mut framed_req = req;
    framed_req.push(b'\n');
    client.write_all(&framed_req).unwrap();
    client.shutdown(std::net::Shutdown::Write).unwrap();

    let mut worker = ResidentAstWorker::new();
    let stopped =
        handle_worker_connection(&mut server, &canonical_root, "worker-secret", &mut worker)
            .unwrap();
    drop(server);
    assert!(!stopped);

    let mut reader = std::io::BufReader::new(client);
    let mut header = String::new();
    std::io::BufRead::read_line(&mut reader, &mut header).unwrap();
    let trimmed = header.trim();
    assert!(
        trimmed.contains("\"success\":true"),
        "expected success:true in worker response header, got: {trimmed}"
    );
    assert!(
        trimmed.contains("\"oversized_files\":1"),
        "expected oversized_files:1 in worker response header, got: {trimmed}"
    );
}
