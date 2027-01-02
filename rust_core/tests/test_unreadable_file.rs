//! One file that cannot be opened is a gap in the answer, not a reason to drop the answer.

use std::fs;
use std::path::Path;
use std::process::Command;

use tempfile::tempdir;

/// Makes `file` impossible to open until the guard is dropped. `None` if this process still can.
#[cfg(windows)]
fn lock(file: &Path) -> Option<impl Drop> {
    use std::os::windows::fs::OpenOptionsExt;
    struct Held(#[allow(dead_code)] fs::File);
    impl Drop for Held {
        fn drop(&mut self) {}
    }
    let held = fs::OpenOptions::new()
        .read(true)
        .share_mode(0)
        .open(file)
        .unwrap();
    Some(Held(held))
}

#[cfg(unix)]
fn lock(file: &Path) -> Option<impl Drop> {
    use std::os::unix::fs::PermissionsExt;
    struct Locked(std::path::PathBuf);
    impl Drop for Locked {
        fn drop(&mut self) {
            fs::set_permissions(&self.0, fs::Permissions::from_mode(0o644)).unwrap();
        }
    }
    let guard = Locked(file.to_path_buf());
    fs::set_permissions(file, fs::Permissions::from_mode(0o000)).unwrap();
    // Root reads it anyway.
    fs::File::open(file).is_err().then_some(guard)
}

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
fn an_unreadable_file_keeps_the_other_matches_and_marks_the_answer_incomplete() {
    let dir = tempdir().unwrap();
    for name in ["a.txt", "b.txt", "c.txt"] {
        fs::write(dir.path().join(name), "foo\n").unwrap();
    }
    let Some(_held) = lock(&dir.path().join("b.txt")) else {
        return;
    };
    let routes: [&[&str]; 8] = [
        &["search", "--json", "foo", "."],
        &["search", "--ndjson", "foo", "."],
        &["search", "--ndjson", "--sort", "path", "foo", "."],
        &["search", "--json", "-C", "1", "foo", "."],
        &["search", "--json", "-F", "-e", "foo", "-e", "zzz", "."],
        &["search", "--json", "-e", "fo+", "-e", "zzz", "."],
        &["search", "--json", "foo", "a.txt", "b.txt", "c.txt"],
        &["search", "--cpu", "-C", "1", "foo", "."],
    ];
    for args in routes {
        let (code, out, err) = tg(dir.path(), args);
        assert_eq!(code, Some(2), "{args:?}\n{out}\n{err}");
        assert!(
            out.contains("a.txt") && out.contains("c.txt"),
            "{args:?}\n{out}\n{err}"
        );
        assert!(err.contains("b.txt"), "{args:?}\n{err}");
        if args.contains(&"--json") {
            let payload: serde_json::Value = serde_json::from_str(&out).unwrap();
            assert_eq!(payload["result_incomplete"], true, "{args:?}\n{out}");
            assert_eq!(payload["incomplete_reason_class"], "unreadable_path");
            assert_eq!(payload["incomplete_paths_count"], 1, "{args:?}\n{out}");
        } else if args.contains(&"--ndjson") {
            assert!(out.contains("\"result_incomplete\":true"), "{out}");
        }
    }
}

#[test]
fn the_only_named_file_being_unreadable_is_an_error() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("b.txt"), "foo\n").unwrap();
    let Some(_held) = lock(&dir.path().join("b.txt")) else {
        return;
    };
    for args in [
        &["search", "--json", "foo", "b.txt"][..],
        &["search", "--ndjson", "foo", "b.txt"],
        &["search", "--json", "-F", "-e", "foo", "-e", "zzz", "b.txt"],
    ] {
        let (code, out, err) = tg(dir.path(), args);
        assert_eq!(code, Some(2), "{args:?}\n{out}\n{err}");
        assert!(out.contains("b.txt"), "{args:?}\n{out}\n{err}");
        assert!(!out.contains("\"matches\""), "{args:?}\n{out}");
    }
}
