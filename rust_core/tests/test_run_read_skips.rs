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
        assert_eq!(
            fs::read_to_string(dir.path().join("second_name.py")).unwrap(),
            "foo(2)\n"
        );
        // A rewrite of a folder may already have written the ordinary file beside it.
        fs::write(src.join("a.py"), "foo(1)\n").unwrap();
    }
}
