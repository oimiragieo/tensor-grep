//! A search goes line by line, so a pattern that needs a line break can never match.
//! ripgrep refuses it with exit code 2; "no match" would be a wrong answer.
use std::fs;
use std::path::Path;
use std::process::{Command, Output};

use tempfile::tempdir;

fn tg(dir: &Path, args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("search")
        .args(args)
        .current_dir(dir)
        .env("TG_DISABLE_RG", "1")
        .output()
        .unwrap()
}

#[test]
fn a_line_break_in_the_pattern_is_an_error_and_not_no_match() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.py"), "x = 1\nfoo\nbar foo\n").unwrap();
    for mode in [
        &["--json"][..],
        &["--ndjson"],
        &["--cpu"],
        &["--index"],
        &["--index", "--json"],
        &[],
    ] {
        for pattern in [
            &["foo\\n"][..],
            &["foo[\\n]"],
            &["foo(\\n|$)"],
            &["-F", "foo\nbar"],
        ] {
            let args = [mode, pattern, &["a.py"]].concat();
            let out = tg(dir.path(), &args);
            // The JSON modes report an error on stdout.
            let said = String::from_utf8_lossy(&[out.stdout, out.stderr].concat()).into_owned();
            assert_eq!(out.status.code(), Some(2), "{args:?}: {said}");
            assert!(said.contains("not allowed in a regex"), "{args:?}: {said}");
        }
    }
    // Every line used to be printed here.
    let out = tg(dir.path(), &["--cpu", "-v", "foo\\n", "a.py"]);
    assert_eq!((out.status.code(), out.stdout.len()), (Some(2), 0));
    // One bad pattern among several is enough.
    for mode in ["--json", "--ndjson", "--cpu"] {
        for bad in [&["-e", "foo\\n"][..], &["-F", "-e", "foo\nbar"]] {
            let args = [&[mode], bad, &["-e", "x", "a.py"]].concat();
            assert_eq!(tg(dir.path(), &args).status.code(), Some(2), "{args:?}");
        }
    }
}

#[test]
fn a_character_set_that_could_hold_a_line_break_still_works() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.py"), "x = 1\nfoo\nbar foo\n").unwrap();
    for mode in ["--cpu", "--index"] {
        for (pattern, lines) in [("[^a]\\s", 2), ("foo\\s*$", 2), ("(?s)r.f", 1)] {
            let out = tg(dir.path(), &[mode, pattern, "a.py"]);
            assert_eq!(out.status.code(), Some(0), "{mode} {pattern}");
            let stdout = String::from_utf8_lossy(&out.stdout);
            assert_eq!(stdout.lines().count(), lines, "{mode} {pattern}: {stdout}");
        }
    }
}

#[test]
fn replace_also_changes_a_line_that_is_not_utf8() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("latin.txt"), b"caf\xe9 foo\n").unwrap();
    let out = tg(dir.path(), &["--cpu", "-r", "X", "foo", "latin.txt"]);
    assert_eq!(out.status.code(), Some(0));
    assert!(out.stdout.ends_with(b"caf\xe9 X\n"), "{:?}", out.stdout);

    let out = tg(dir.path(), &["--json", "-r", "X", "foo", "latin.txt"]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(stdout.contains("Y2Fm6SBY"), "{stdout}"); // base64 of the same line

    let args = ["--json", "-o", "-r", "<$0>", "foo", "latin.txt"];
    let out = tg(dir.path(), &args);
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(stdout.contains("<foo>"), "{stdout}");
}
