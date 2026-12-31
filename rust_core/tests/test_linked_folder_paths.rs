//! `--json` and `--ndjson` name a linked file or folder as the user wrote it.

use std::path::Path;
use std::process::{Command, Stdio};

fn link(dir: &Path, name: &str, target: &str) {
    let (name, target) = (dir.join(name), dir.join(target));
    #[cfg(unix)]
    std::os::unix::fs::symlink(target, name).unwrap();
    #[cfg(windows)]
    if target.is_dir() {
        // A junction needs no privilege.
        let status = Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .args([name, target])
            .status()
            .unwrap();
        assert!(status.success());
    } else {
        std::os::windows::fs::symlink_file(target, name).unwrap();
    }
}

fn fixture() -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    std::fs::create_dir(dir.path().join("realdir")).unwrap();
    std::fs::write(dir.path().join("realdir/a.txt"), "foo\n").unwrap();
    link(dir.path(), "linkdir", "realdir");
    link(dir.path(), "linkfile.txt", "realdir/a.txt");
    dir
}

/// Every file name in the output, from `--json` or `--ndjson`.
fn files(dir: &Path, args: &[&str]) -> Vec<String> {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("search")
        .args(args)
        .current_dir(dir)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    let stdout = String::from_utf8(output.stdout).unwrap();
    assert!(output.status.success(), "{args:?}: {stdout}");

    let mut files = Vec::new();
    for line in stdout.lines() {
        let value: serde_json::Value = serde_json::from_str(line).unwrap();
        let matches = value["matches"].as_array().cloned();
        for matched in matches.unwrap_or_else(|| vec![value.clone()]) {
            files.push(matched["file"].as_str().unwrap().to_string());
        }
        if let Some(paths) = value["matched_file_paths"].as_array() {
            files.extend(paths.iter().map(|p| p.as_str().unwrap().to_string()));
        }
    }
    assert!(!files.is_empty(), "{args:?}: {stdout}");
    files
}

#[test]
fn structured_output_names_a_link_as_written() {
    let dir = fixture();
    let absolute = dir.path().join("linkdir").to_str().unwrap().to_string();

    for form in [
        &["--json", "foo"][..],
        &["--force-cpu", "--json", "foo"],
        &["--ndjson", "foo"],
        &["--ndjson", "--sort", "path", "foo"],
        &["-F", "-e", "foo", "-e", "zzz", "--json"],
    ] {
        for (given, expected) in [
            ("linkdir", Path::new("linkdir").join("a.txt")),
            (absolute.as_str(), Path::new(&absolute).join("a.txt")),
            ("linkfile.txt", Path::new("linkfile.txt").to_path_buf()),
        ] {
            let args = [form, &[given]].concat();
            for file in files(dir.path(), &args) {
                assert_eq!(Path::new(&file), expected, "{args:?}");
            }
        }
    }
}

/// `-l` names, the reference for what each argument is called.
fn plain_names(dir: &Path, paths: &[&str]) -> Vec<std::path::PathBuf> {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["search", "-l", "foo"])
        .args(paths)
        .current_dir(dir)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    let stdout = String::from_utf8(output.stdout).unwrap();
    stdout.lines().map(std::path::PathBuf::from).collect()
}

#[test]
fn a_typed_path_inside_a_linked_folder_keeps_its_name() {
    let dir = fixture();
    std::fs::create_dir(dir.path().join("realdir/sub")).unwrap();
    std::fs::write(dir.path().join("realdir/sub/b.txt"), "foo\n").unwrap();
    let root = std::fs::canonicalize(dir.path()).unwrap();
    let root = Path::new(root.to_str().unwrap().trim_start_matches(r"\\?\"));
    let real = root.join("realdir");
    let link = Path::new("linkdir");

    for (typed, expected) in [
        (
            real.join("sub"),
            [real.join("sub").join("b.txt"), link.join("a.txt")],
        ),
        (
            real.join("a.txt"),
            [real.join("a.txt"), link.join("sub").join("b.txt")],
        ),
    ] {
        let paths = [typed.to_str().unwrap(), "linkdir"];
        let reference = plain_names(dir.path(), &paths);
        for form in [
            &["--json"][..],
            &["--ndjson"],
            &["--json", "-C1"],
            &["--json", "-o"],
            &["--json", "-m1"],
            &["--json", "--sort", "path"],
        ] {
            let args = [form, &["foo"], &paths].concat();
            let names = files(dir.path(), &args);
            let names: Vec<_> = names.iter().map(std::path::PathBuf::from).collect();
            for name in &expected {
                assert!(names.contains(name), "{args:?}: {names:?}");
            }
            for name in &names {
                assert!(expected.contains(name), "{args:?}: {names:?}");
                assert!(reference.contains(name), "{args:?}: {reference:?}");
            }
        }
    }
}

#[test]
fn matches_are_ordered_by_the_printed_name() {
    let dir = tempfile::tempdir().unwrap();
    for (folder, name) in [("z_real", "la"), ("a_real", "lz")] {
        std::fs::create_dir(dir.path().join(folder)).unwrap();
        std::fs::write(dir.path().join(folder).join("f.txt"), "foo\n").unwrap();
        link(dir.path(), name, folder);
    }

    for form in [&["--json"][..], &["--ndjson", "--sort", "path"]] {
        let args = [form, &["foo", "la", "lz"]].concat();
        let names = files(dir.path(), &args);
        assert_eq!(
            Path::new(&names[0]),
            Path::new("la").join("f.txt"),
            "{args:?}"
        );
        assert_eq!(
            Path::new(&names[1]),
            Path::new("lz").join("f.txt"),
            "{args:?}"
        );
    }
}
