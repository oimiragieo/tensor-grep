//! What read-only `tg run` does with a file it treats specially.

use std::fs;
use std::path::Path;
use std::process::Command;

use tempfile::tempdir;

fn tg(dir: &Path, args: &[&str]) -> (Option<i32>, String, String) {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir)
        .args(args)
        .output()
        .unwrap();
    (
        output.status.code(),
        String::from_utf8_lossy(&output.stdout).into_owned(),
        String::from_utf8_lossy(&output.stderr).into_owned(),
    )
}

#[test]
fn a_hard_linked_file_is_searched_but_never_rewritten() {
    let dir = tempdir().unwrap();
    let src = dir.path().join("src");
    fs::create_dir(&src).unwrap();
    fs::write(src.join("a.py"), "foo(1)\n").unwrap();
    fs::write(src.join("b.py"), "foo(2)\n").unwrap();
    fs::hard_link(src.join("b.py"), dir.path().join("second_name.py")).unwrap();

    for target in ["src", "src/b.py"] {
        let (code, out, err) = tg(
            dir.path(),
            &["run", "--lang", "python", "-p", "foo($A)", target],
        );
        assert_eq!(code, Some(0), "{target}\n{out}\n{err}");
        assert!(out.contains("foo(2)"), "{target}\n{out}\n{err}");
        let (code, out, err) = tg(
            dir.path(),
            &["run", "--lang", "python", "--json", "-p", "foo($A)", target],
        );
        assert_eq!(code, Some(0), "{target}\n{out}\n{err}");
        assert!(out.contains("foo(2)"), "{target}\n{out}\n{err}");

        let (code, out, err) = tg(
            dir.path(),
            &[
                "run",
                "--lang",
                "python",
                "-p",
                "foo($A)",
                "--rewrite",
                "bar($A)",
                "--apply",
                target,
            ],
        );
        assert_ne!(code, Some(0), "{target}\n{out}\n{err}");
        assert!(
            format!("{out}{err}").contains("multiply-linked"),
            "{out}\n{err}"
        );
        // The way forward is named.
        assert!(
            err.contains(".ignore") && err.contains("copy"),
            "{out}\n{err}"
        );
        assert_eq!(
            fs::read_to_string(dir.path().join("second_name.py")).unwrap(),
            "foo(2)\n"
        );
        // Nothing is written, the ordinary file beside it neither.
        assert_eq!(fs::read_to_string(src.join("a.py")).unwrap(), "foo(1)\n");
    }
}

#[test]
fn no_write_route_replaces_a_hard_linked_file() {
    let dir = tempdir().unwrap();
    let src = dir.path().join("src");
    fs::create_dir(&src).unwrap();
    fs::write(src.join("b.py"), "foo(2)\n").unwrap();
    fs::hard_link(src.join("b.py"), dir.path().join("second_name.py")).unwrap();
    fs::write(
        dir.path().join("batch.json"),
        r#"{"rewrites":[{"pattern":"foo($A)","replacement":"bar($A)","lang":"python"}]}"#,
    )
    .unwrap();
    let single = ["-p", "foo($A)", "--rewrite", "bar($A)"];
    let batch = ["--batch-rewrite", "batch.json"];
    for (rules, flags) in [
        (&single[..], &["--verify"][..]),
        (&single[..], &["--json"]),
        (&batch[..], &[]),
    ] {
        let mut args = vec!["run", "--lang", "python", "--apply"];
        args.extend_from_slice(rules);
        args.extend_from_slice(flags);
        args.push("src");
        let (code, out, err) = tg(dir.path(), &args);
        assert_ne!(code, Some(0), "{args:?}\n{out}\n{err}");
        assert!(
            format!("{out}{err}").contains("multiply-linked"),
            "{args:?}\n{out}\n{err}"
        );
        // Still one file under two names.
        fs::write(dir.path().join("second_name.py"), "foo(9)\n").unwrap();
        assert_eq!(fs::read_to_string(src.join("b.py")).unwrap(), "foo(9)\n");
        fs::write(dir.path().join("second_name.py"), "foo(2)\n").unwrap();
    }
}

fn utf16(text: &str) -> Vec<u8> {
    let mut bytes = vec![0xFF, 0xFE];
    bytes.extend(text.encode_utf16().flat_map(u16::to_le_bytes));
    bytes
}

#[test]
fn a_utf16_file_marks_the_answer_incomplete_and_a_binary_file_does_not() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
    fs::write(dir.path().join("bin.py"), b"foo(3)\0\x01\x02\n").unwrap();
    let run = |extra: &[&str]| {
        let mut args = vec!["run", "--lang", "python", "-p", "foo($A)"];
        args.extend_from_slice(extra);
        tg(dir.path(), &args)
    };
    for extra in [&["."][..], &["--json", "."], &["bin.py"]] {
        let (code, out, err) = run(extra);
        assert_ne!(code, Some(2), "{extra:?}\n{out}\n{err}");
        assert!(!err.contains("bin.py"), "{extra:?}\n{err}");
    }

    fs::write(dir.path().join("wide.py"), utf16("foo(2)\n")).unwrap();
    for extra in [
        &["."][..],
        &["--json", "."],
        &["--files-with-matches", "."],
        &["wide.py"],
        &["--json", "wide.py"],
    ] {
        let (code, out, err) = run(extra);
        assert_eq!(code, Some(2), "{extra:?}\n{out}\n{err}");
        assert!(
            err.contains("wide.py") && err.contains("UTF-16"),
            "{extra:?}\n{err}"
        );
        assert!(!err.contains("bin.py"), "{extra:?}\n{err}");
        if extra.contains(&"--json") {
            let payload: serde_json::Value = serde_json::from_str(&out).unwrap();
            assert_eq!(payload["result_incomplete"], true, "{out}");
            assert_eq!(
                payload["incomplete_reason_class"], "unreadable_path",
                "{out}"
            );
            assert_eq!(payload["incomplete_paths_count"], 1, "{out}");
        }
    }
}

#[cfg(windows)]
#[test]
fn a_locked_file_that_stops_the_run_is_named() {
    use std::os::windows::fs::OpenOptionsExt;
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
    fs::write(dir.path().join("held.py"), "foo(2)\n").unwrap();
    let _held = fs::OpenOptions::new()
        .read(true)
        .share_mode(0)
        .open(dir.path().join("held.py"))
        .unwrap();
    for target in [".", "held.py"] {
        for json in [&[][..], &["--json"]] {
            let mut args = vec!["run", "--lang", "python", "-p", "foo($A)", target];
            args.extend_from_slice(json);
            let (code, out, err) = tg(dir.path(), &args);
            assert_ne!(code, Some(0), "{args:?}\n{out}\n{err}");
            assert!(
                format!("{out}{err}").contains("held.py"),
                "{args:?}\n{out}\n{err}"
            );
        }
    }
}

#[cfg(unix)]
#[test]
fn a_locked_file_that_stops_the_run_is_named() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempdir().unwrap();
    let held = dir.path().join("held.py");
    fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
    fs::write(&held, "foo(2)\n").unwrap();
    fs::set_permissions(&held, fs::Permissions::from_mode(0o000)).unwrap();
    if fs::File::open(&held).is_ok() {
        return; // root reads it anyway
    }
    for target in [".", "held.py"] {
        for json in [&[][..], &["--json"]] {
            let mut args = vec!["run", "--lang", "python", "-p", "foo($A)", target];
            args.extend_from_slice(json);
            let (code, out, err) = tg(dir.path(), &args);
            assert_ne!(code, Some(0), "{args:?}\n{out}\n{err}");
            assert!(
                format!("{out}{err}").contains("held.py"),
                "{args:?}\n{out}\n{err}"
            );
        }
    }
}

#[test]
fn a_utf16_file_makes_a_scan_incomplete_and_is_named_once() {
    let dir = tempdir().unwrap();
    fs::create_dir(dir.path().join("rules")).unwrap();
    fs::write(
        dir.path().join("sgconfig.yml"),
        "ruleDirs: [rules]\nlanguage: python\n",
    )
    .unwrap();
    // Two rules: the file is still counted once.
    for (id, pattern) in [("r1", "foo($A)"), ("r2", "bar($A)")] {
        fs::write(
            dir.path().join("rules").join(format!("{id}.yml")),
            format!("id: {id}\nlanguage: python\nrule:\n  pattern: {pattern}\n"),
        )
        .unwrap();
    }
    fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
    let (code, out, err) = tg(dir.path(), &["scan"]);
    assert_eq!(code, Some(0), "{out}\n{err}");

    fs::write(dir.path().join("wide.py"), utf16("foo(2)\n")).unwrap();
    let (code, out, err) = tg(dir.path(), &["scan"]);
    assert_eq!(code, Some(2), "{out}\n{err}");
    assert!(out.contains("Scan completed."), "{out}");
    assert!(err.contains("tg: 1 UTF-16 source file(s)"), "{err}");
    assert_eq!(err.matches("wide.py").count(), 1, "{err}");

    // The same scan through the resident worker.
    let mut worker = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .args(["worker", "--port", "0"])
        .spawn()
        .unwrap();
    let port_file = dir.path().join(".tg_cache/ast/worker_port.txt");
    for _ in 0..200 {
        if port_file.exists() {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .env("TG_RESIDENT_AST", "1")
        .arg("scan")
        .output();
    let served = port_file.exists();
    worker.kill().unwrap();
    worker.wait().unwrap();
    let output = output.unwrap();
    let err = String::from_utf8_lossy(&output.stderr);
    assert!(served, "the worker did not start");
    assert_eq!(output.status.code(), Some(2), "{err}");
    assert_eq!(err.matches("wide.py").count(), 1, "{err}");
}

#[test]
fn a_rewrite_names_utf16_files_and_apply_changes_nothing() {
    let dir = tempdir().unwrap();
    let src = dir.path().join("src");
    fs::create_dir(&src).unwrap();
    fs::write(src.join("a.py"), "foo(1)\n").unwrap();
    fs::write(src.join("wide.py"), utf16("foo(2)\n")).unwrap();
    fs::write(src.join("bin.py"), b"foo(3)\0\x01\x02\n").unwrap();
    fs::write(
        dir.path().join("batch.json"),
        r#"{"rewrites":[{"pattern":"foo($A)","replacement":"bar($A)","lang":"python"}]}"#,
    )
    .unwrap();
    let single = ["-p", "foo($A)", "--rewrite", "bar($A)"];
    let batch = ["--batch-rewrite", "batch.json"];
    let run = |rules: &[&str], flags: &[&str], target: &str| {
        let mut args = vec!["run", "--lang", "python"];
        args.extend_from_slice(rules);
        args.extend_from_slice(flags);
        args.push(target);
        tg(dir.path(), &args)
    };
    for rules in [&single[..], &batch[..]] {
        for flags in [&[][..], &["--diff"], &["--json"], &["--diff", "--json"]] {
            for target in ["src", "src/wide.py"] {
                let (code, out, err) = run(rules, flags, target);
                let label = format!("{rules:?} {flags:?} {target}\n{out}\n{err}");
                assert_eq!(code, Some(2), "{label}");
                assert!(err.contains("wide.py") && err.contains("UTF-16"), "{label}");
                assert!(!err.contains("bin.py"), "{label}");
                if flags.contains(&"--json") {
                    let payload: serde_json::Value = serde_json::from_str(&out).unwrap();
                    let plan = payload.get("plan").unwrap_or(&payload);
                    assert_eq!(plan["result_incomplete"], true, "{label}");
                }
            }
        }
        for flags in [
            &["--apply"][..],
            &["--apply", "--json"],
            &["--apply", "--verify"],
        ] {
            let (code, out, err) = run(rules, flags, "src");
            let label = format!("{rules:?} {flags:?}\n{out}\n{err}");
            assert_eq!(code, Some(2), "{label}");
            let text = format!("{out}{err}");
            assert!(
                text.contains("wide.py") && text.contains(".ignore"),
                "{label}"
            );
            assert_eq!(
                fs::read_to_string(src.join("a.py")).unwrap(),
                "foo(1)\n",
                "{label}"
            );
        }
    }
    // The way out that the message names.
    fs::write(src.join(".ignore"), "wide.py\n").unwrap();
    let (code, out, err) = run(&single, &["--apply"], "src");
    assert_eq!(code, Some(0), "{out}\n{err}");
    assert_eq!(fs::read_to_string(src.join("a.py")).unwrap(), "bar(1)\n");
}

#[test]
fn an_incomplete_answer_gets_no_no_match_advice() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("wide.py"), utf16("foo(2)\n")).unwrap();
    for extra in [&[][..], &["--json"]] {
        let mut args = vec!["run", "--lang", "python", "-p", "def $N($$$A): $$$B", "."];
        args.extend_from_slice(extra);
        let (code, out, err) = tg(dir.path(), &args);
        assert_eq!(code, Some(2), "{extra:?}\n{out}\n{err}");
        assert!(!out.contains("remediation"), "{extra:?}\n{out}");
        assert!(!err.contains("--selector"), "{extra:?}\n{err}");
    }
    let (code, out, err) = tg(
        dir.path(),
        &[
            "run",
            "--lang",
            "python",
            "-p",
            "foo($A)",
            "--rewrite",
            "bar($A)",
            ".",
        ],
    );
    assert_eq!(code, Some(2), "{out}\n{err}");
    assert!(!err.contains("no matches found"), "{err}");
}
