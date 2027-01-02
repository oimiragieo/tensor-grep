//! An index must not change which lines match.

use std::fs;
use std::path::Path;
use std::process::Command;

use tempfile::tempdir;

fn search(dir: &Path, args: &[&str]) -> (Option<i32>, Vec<(String, u64)>, String) {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir)
        .arg("search")
        .args(args)
        .output()
        .unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
    let payload: serde_json::Value = serde_json::from_str(&stdout).unwrap_or_default();
    let mut matches: Vec<(String, u64)> = payload["matches"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|m| {
            let file = m["file"].as_str().unwrap();
            let name = Path::new(file).file_name().unwrap().to_string_lossy();
            (name.into_owned(), m["line"].as_u64().unwrap())
        })
        .collect();
    matches.sort();
    (output.status.code(), matches, stdout)
}

#[test]
fn an_index_does_not_change_the_matches_of_a_plain_search() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("ascii.txt"), "foo-bar\n").unwrap();
    fs::write(dir.path().join("latin1.txt"), b"foo\xe9bar\n").unwrap();
    let routes: [&[&str]; 5] = [
        &["--json", "foo.*bar", "."],
        &["--json", "foo(?-u:.)+bar", "."],
        &["--json", "-i", "FOO.*BAR", "."],
        &["--json", "-F", "foo", "."],
        &["--json", "-F", "-i", "FOO", "."],
    ];
    let before: Vec<_> = routes.iter().map(|args| search(dir.path(), args)).collect();
    search(dir.path(), &["--index", "zzzz", "."]);
    for (args, (code, matches, out)) in routes.iter().zip(before) {
        let (indexed_code, indexed, indexed_out) = search(dir.path(), args);
        assert!(
            indexed_out.contains("index"),
            "the index was not used: {args:?}\n{indexed_out}"
        );
        assert_eq!(
            (indexed_code, indexed),
            (code, matches),
            "{args:?}\n{out}\n{indexed_out}"
        );
    }
}
