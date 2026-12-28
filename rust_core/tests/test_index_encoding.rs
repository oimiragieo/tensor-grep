//! A search through an index returns what a search without one returns, for every file with a
//! byte order mark.
use serde_json::Value;
use std::fs;
use std::path::Path;
use tempfile::tempdir;
use tensor_grep_rs::index::TrigramIndex;
use tensor_grep_rs::index_cache::resolve_index_paths;
use tensor_grep_rs::index_mmap::{mmap_index_path, MmapIndex};
#[path = "common/index_helpers.rs"]
#[allow(dead_code, unused_imports)]
mod common;
use common::{parse_per_file_counts, tg};

fn utf16(text: &str, unit: fn(u16) -> [u8; 2]) -> Vec<u8> {
    std::iter::once(0xFEFF)
        .chain(text.encode_utf16())
        .flat_map(unit)
        .collect()
}

fn utf16le(text: &str) -> Vec<u8> {
    utf16(text, u16::to_le_bytes)
}

/// The same two lines in all four encodings.
fn mixed_corpus(dir: &Path) {
    let text = "using System;\nneedle here\n";
    fs::write(dir.join("utf8.txt"), text).unwrap();
    fs::write(dir.join("utf8bom.txt"), format!("\u{FEFF}{text}")).unwrap();
    fs::write(dir.join("le.txt"), utf16le(text)).unwrap();
    fs::write(dir.join("be.txt"), utf16(text, u16::to_be_bytes)).unwrap();
}

fn run(target: &Path, args: &[&str]) -> (Option<i32>, String) {
    let output = tg().arg("search").args(args).arg(target).output().unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
    assert!(
        matches!(output.status.code(), Some(0 | 1)),
        "args={args:?} stdout={stdout} stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    (output.status.code(), stdout)
}

#[derive(Debug, PartialEq)]
struct Found {
    code: Option<i32>,
    lines: Vec<(String, u64, String)>,
    binary_files: u64,
}

/// `--json` results and the backend that produced them.
fn json(target: &Path, args: &[&str], pattern: &str) -> (Found, String) {
    let mut all = args.to_vec();
    all.extend(["--json", pattern]);
    let (code, stdout) = run(target, &all);
    let value: Value = serde_json::from_str(&stdout).unwrap();
    let mut lines: Vec<(String, u64, String)> = value["matches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|found| {
            let file = Path::new(found["file"].as_str().unwrap());
            (
                file.file_name().unwrap().to_string_lossy().into_owned(),
                found["line"].as_u64().unwrap(),
                found["text"].as_str().unwrap().to_string(),
            )
        })
        .collect();
    lines.sort();
    let found = Found {
        code,
        lines,
        binary_files: value["binary_match_files"].as_u64().unwrap_or(0),
    };
    let backend = value["routing_backend"].as_str().unwrap().to_string();
    (found, backend)
}

/// Searches without an index, with `--index`, then plainly again (now served by the index).
fn same_through_index(dir: &Path, pattern: &str) -> Found {
    let (plain, backend) = json(dir, &[], pattern);
    assert_ne!(backend, "TrigramIndex", "the reference used an index");
    assert_eq!(
        json(dir, &["--index"], pattern).0,
        plain,
        "--index {pattern}"
    );
    let (warm, backend) = json(dir, &[], pattern);
    assert_eq!(backend, "TrigramIndex", "{pattern}");
    assert_eq!(warm, plain, "warm index {pattern}");
    fs::remove_file(resolve_index_paths(dir.to_str().unwrap()).write_path).unwrap();
    let mmap = mmap_index_path(&resolve_index_paths(dir.to_str().unwrap()).write_path);
    let _ = fs::remove_file(mmap);
    plain
}

fn found_in(found: &Found) -> Vec<(&str, u64)> {
    found
        .lines
        .iter()
        .map(|(file, line, _)| (file.as_str(), *line))
        .collect()
}

#[test]
fn all_encodings_match_with_and_without_index() {
    let dir = tempdir().unwrap();
    mixed_corpus(dir.path());
    for (pattern, line) in [("needle", 2), ("^using", 1)] {
        let found = same_through_index(dir.path(), pattern);
        assert_eq!(
            found_in(&found),
            [
                ("be.txt", line),
                ("le.txt", line),
                ("utf8.txt", line),
                ("utf8bom.txt", line)
            ],
            "{pattern}"
        );
    }
}

#[test]
fn count_and_files_with_matches_agree_with_a_warm_index() {
    let dir = tempdir().unwrap();
    mixed_corpus(dir.path());
    let count = |args: &[&str]| parse_per_file_counts(run(dir.path(), args).1.as_bytes());
    let files = || {
        let mut names: Vec<String> = run(dir.path(), &["-l", "needle"])
            .1
            .lines()
            .map(|line| {
                let name = Path::new(line).file_name().unwrap();
                name.to_string_lossy().into_owned()
            })
            .collect();
        names.sort();
        names
    };
    let plain_count = count(&["--count", "needle"]);
    let plain_files = files();
    assert_eq!(plain_files.len(), 4);
    run(dir.path(), &["--index", "needle"]);
    assert_eq!(count(&["--index", "--count", "needle"]), plain_count);
    assert_eq!(count(&["--count", "needle"]), plain_count);
    // The index refuses -l, so a warm index must fall back.
    assert_eq!(files(), plain_files);
}

#[test]
fn line_numbers_come_from_the_decoded_text() {
    let dir = tempdir().unwrap();
    // U+010A is stored as the bytes 0A 01.
    let text = "\u{10A}\nfiller\nneedle after\n";
    fs::write(dir.path().join("u.txt"), utf16le(text)).unwrap();
    assert_eq!(
        found_in(&same_through_index(dir.path(), "needle")),
        [("u.txt", 3)]
    );
}

#[test]
fn a_real_nul_still_makes_a_utf16_file_binary() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.txt"), "needle plain\n").unwrap();
    fs::write(dir.path().join("u.txt"), utf16le("needle before\n\0\n")).unwrap();
    let found = same_through_index(dir.path(), "needle");
    assert_eq!(found_in(&found), [("a.txt", 1)]);
    assert_eq!(found.binary_files, 1);
}

/// What `--json` (and, if `counted`, `--count`) reports for a file named on the command line:
/// without an index, with `--index`, then plainly again (now served by the index). All three
/// must be equal.
fn named_file_through_index(bytes: &[u8], counted: bool) -> Found {
    let dir = tempdir().unwrap();
    let path = dir.path().join("f.txt");
    fs::write(&path, bytes).unwrap();
    let count = |args: &[&str]| {
        if !counted {
            return (None, String::new());
        }
        let mut all = args.to_vec();
        all.extend(["--count", "needle"]);
        let (code, stdout) = run(&path, &all);
        (code, stdout.trim().to_string())
    };

    let (plain, backend) = json(&path, &[], "needle");
    assert_ne!(backend, "TrigramIndex", "the reference used an index");
    let plain_count = count(&[]);
    assert_eq!(json(&path, &["--index"], "needle").0, plain, "--index");
    assert_eq!(count(&["--index"]), plain_count, "--index --count");
    let (warm, backend) = json(&path, &[], "needle");
    assert_eq!(backend, "TrigramIndex");
    assert_eq!(warm, plain, "warm index");
    assert_eq!(count(&[]), plain_count, "warm --count");
    if counted {
        assert_eq!(plain_count, (Some(0), "2".to_string()));
    }
    plain
}

#[test]
fn a_named_utf16_file_is_searched_past_a_late_nul_like_utf8() {
    let filler = "x".repeat(70 * 1024);
    let late = [
        format!("needle\n{filler}\n\0\nneedle again\n"),
        format!("needle\n{filler}\nneedle \0 again\n"),
    ];
    let early = "needle\n\0\nneedle again\n".to_string();
    let encodings: [fn(&str) -> Vec<u8>; 3] = [
        |text| text.as_bytes().to_vec(),
        |text| format!("\u{FEFF}{text}").into_bytes(),
        utf16le,
    ];
    for encode in encodings {
        for text in &late {
            let found = named_file_through_index(&encode(text), true);
            assert_eq!(found.lines.len(), 2);
            assert_eq!((found.code, found.binary_files), (Some(0), 0));
        }
        // No `--count` here: an index reports the binary notice where ripgrep counts the lines.
        let found = named_file_through_index(&encode(&early), false);
        assert_eq!((found.lines.len(), found.binary_files), (0, 1));
    }
}

/// `mib` MiB of filler lines with the needle on the last one.
fn large_text(mib: usize, bytes_per_char: usize) -> (String, u64) {
    let filler = format!("{}\n", "x".repeat(1023));
    let count = mib * 1024 / bytes_per_char;
    let text = format!("using head;\n{}needle tail\n", filler.repeat(count));
    (text, count as u64 + 2)
}

#[test]
fn large_utf16_file_is_scanned_without_postings() {
    let dir = tempdir().unwrap();
    let (text, last) = large_text(11, 2);
    fs::write(dir.path().join("big.txt"), utf16le(&text)).unwrap();
    assert_eq!(
        found_in(&same_through_index(dir.path(), "needle")),
        [("big.txt", last)]
    );
}

#[test]
fn files_over_the_parallel_chunk_threshold_are_decoded() {
    let dir = tempdir().unwrap();
    for (name, bytes_per_char) in [("le.txt", 2), ("utf8bom.txt", 1)] {
        let (text, last) = large_text(51, bytes_per_char);
        let bytes = if bytes_per_char == 2 {
            utf16le(&text)
        } else {
            format!("\u{FEFF}{text}").into_bytes()
        };
        let path = dir.path().join(name);
        fs::write(&path, bytes).unwrap();
        assert_eq!(found_in(&json(&path, &[], "needle").0), [(name, last)]);
        assert_eq!(found_in(&json(&path, &[], "^using").0), [(name, 1)]);
        let (code, count) = run(&path, &["--count", "needle"]);
        assert_eq!((code, count.trim()), (Some(0), "1"), "{name}");
    }
}

#[test]
fn an_index_from_the_previous_format_is_refused() {
    let dir = tempdir().unwrap();
    mixed_corpus(dir.path());
    let expected = json(dir.path(), &[], "needle").0;
    run(dir.path(), &["--index", "needle"]);

    let index = resolve_index_paths(dir.path().to_str().unwrap()).write_path;
    let mmap = mmap_index_path(&index);
    let mut bytes = fs::read(&index).unwrap();
    bytes[4] = 9;
    fs::write(&index, bytes).unwrap();
    let mut bytes = fs::read(&mmap).unwrap();
    bytes[4..8].copy_from_slice(&5u32.to_le_bytes());
    fs::write(&mmap, bytes).unwrap();

    let error = TrigramIndex::load(&index).unwrap_err().to_string();
    assert!(
        error.contains("unsupported index format version 9"),
        "{error}"
    );
    let error = MmapIndex::open_confined(&mmap).err().unwrap().to_string();
    assert!(
        error.contains("unsupported mmap index version 5"),
        "{error}"
    );

    let (found, backend) = json(dir.path(), &[], "needle");
    assert_ne!(backend, "TrigramIndex");
    assert_eq!(found, expected);
    assert_eq!(json(dir.path(), &["--index"], "needle").0, expected);
    assert_eq!(found.lines.len(), 4);
}

#[test]
fn a_file_rewritten_as_utf16_is_indexed_again() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.txt"), "needle old\n").unwrap();
    run(dir.path(), &["--index", "needle"]);
    fs::write(dir.path().join("a.txt"), utf16le("first\nneedle new\n")).unwrap();

    let (plain, backend) = json(dir.path(), &[], "needle");
    assert_ne!(backend, "TrigramIndex");
    assert_eq!(found_in(&plain), [("a.txt", 2)]);
    assert_eq!(json(dir.path(), &["--index"], "needle").0, plain);
    let (warm, backend) = json(dir.path(), &[], "needle");
    assert_eq!(backend, "TrigramIndex");
    assert_eq!(warm, plain);
}
