//! `tg -iS PATTERN PATH` must behave like `tg search -iS PATTERN PATH`.

use std::path::Path;
use std::process::{Command, Output, Stdio};

fn tg(dir: &Path, args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(args)
        .current_dir(dir)
        .stdin(Stdio::null())
        .output()
        .unwrap()
}

#[test]
fn combined_and_repeated_short_options_match_the_search_form() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("a.txt"), "Foo\nfoo\nbar\n").unwrap();

    for options in [
        &["-iS"][..],
        &["-cl"],
        &["-iA3"],
        &["-i", "-i"],
        &["-F", "-F"],
        &["-v", "-v"],
    ] {
        let rest = [options, &["foo", "a.txt"]].concat();
        let bare = tg(dir.path(), &rest);
        let search = tg(dir.path(), &[&["search"][..], &rest].concat());

        let stderr = String::from_utf8_lossy(&bare.stderr);
        assert_eq!(bare.status.code(), Some(0), "{options:?}: {stderr}");
        assert!(!bare.stdout.is_empty(), "{options:?}");
        assert_eq!(bare.stdout, search.stdout, "{options:?}");
    }
}

#[test]
fn an_unknown_option_is_still_an_error() {
    let dir = tempfile::tempdir().unwrap();

    assert_eq!(tg(dir.path(), &["--bogus", "foo"]).status.code(), Some(2));
}
