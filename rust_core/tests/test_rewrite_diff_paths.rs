//! `git apply` must accept what `tg run --rewrite --diff` prints.

use std::fs;
use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};

use tempfile::tempdir;

fn git_apply(dir: &Path, patch: &[u8]) -> (bool, String) {
    let mut child = Command::new("git")
        .current_dir(dir)
        .env("GIT_CEILING_DIRECTORIES", dir.parent().unwrap())
        .args(["-c", "core.autocrlf=false", "apply", "--verbose", "-"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(patch).unwrap();
    let output = child.wait_with_output().unwrap();
    (
        output.status.success(),
        String::from_utf8_lossy(&output.stderr).into_owned(),
    )
}

#[test]
fn git_apply_accepts_the_diff_for_every_way_of_naming_the_target() {
    let dir = tempdir().unwrap();
    let absolute = dir.path().to_string_lossy().into_owned();
    let file = dir.path().join("sub").join("b c.py");
    let absolute_file = file.to_string_lossy().into_owned();
    let dotted = format!("{absolute}/sub/../sub");
    for target in [
        ".",
        "./sub",
        "sub",
        "sub/b c.py",
        "sub/../sub",
        &dotted,
        &absolute,
        &absolute_file,
    ] {
        fs::create_dir_all(dir.path().join("sub")).unwrap();
        fs::write(dir.path().join("a.py"), "foo(1)\n").unwrap();
        fs::write(&file, "foo(2)\n").unwrap();
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .current_dir(dir.path())
            .args(["run", "--lang", "python", "-p", "foo($A)"])
            .args(["--rewrite", "bar($A)", "--diff", target])
            .output()
            .unwrap();
        let patch = String::from_utf8(output.stdout).unwrap();
        assert!(output.status.success(), "{target}\n{patch}");
        // git marks the end of a name that holds a space with a tab.
        assert!(patch.contains("sub/b c.py\t\n"), "{target}\n{patch}");
        assert!(!patch.contains(".."), "{target}\n{patch}");
        let (applied, log) = git_apply(dir.path(), patch.as_bytes());
        assert!(applied, "{target}\n{patch}\n{log}");
        assert_eq!(fs::read_to_string(&file).unwrap(), "bar(2)\n", "{log}");
    }
}

// Windows does not allow these characters in a name.
#[cfg(unix)]
#[test]
fn git_apply_changes_the_named_file_whatever_characters_the_name_holds() {
    for name in [
        "victim.py\tx.py",
        "victim.py\nx.py",
        "victim.py\rx.py",
        "victim\".py",
        "victim\\.py",
        "victim \u{1}.py",
    ] {
        let dir = tempdir().unwrap();
        fs::write(dir.path().join("victim.py"), "foo(2)\n").unwrap();
        fs::write(dir.path().join(name), "foo(2)\n").unwrap();
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .current_dir(dir.path())
            .args(["run", "--lang", "python", "-p", "foo($A)"])
            .args(["--rewrite", "bar($A)", "--diff", name])
            .output()
            .unwrap();
        let patch = String::from_utf8(output.stdout).unwrap();
        let (applied, log) = git_apply(dir.path(), patch.as_bytes());
        assert!(applied, "{name:?}\n{patch}\n{log}");
        let read = |name: &str| fs::read_to_string(dir.path().join(name)).unwrap();
        assert_eq!(read(name), "bar(2)\n", "{name:?}\n{log}");
        assert_eq!(read("victim.py"), "foo(2)\n", "{name:?}\n{log}");
    }
}
