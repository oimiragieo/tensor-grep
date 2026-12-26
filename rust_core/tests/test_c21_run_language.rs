//! Without `--lang`, `tg run` reads a single file in its own language and everything else as
//! Python, the same for search, preview and apply, through both front doors.

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use tempfile::TempDir;

const SOURCE: &str = "const a = f(1);\n// see f(2)\n";
const REWRITTEN: &str = "const a = h(1);\n// see f(2)\n";
const NOTE: &str = "read as Python";

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .to_path_buf()
}

fn repo_python() -> PathBuf {
    let windows = repo_root().join(".venv").join("Scripts").join("python.exe");
    if windows.exists() {
        return windows;
    }
    repo_root().join(".venv").join("bin").join("python")
}

/// The folder spelled without short (8.3) names or links: either fails the confinement check.
fn long_path(path: &Path) -> PathBuf {
    let real = fs::canonicalize(path).unwrap();
    match real.to_str().and_then(|text| text.strip_prefix(r"\\?\")) {
        Some(plain) => PathBuf::from(plain),
        None => real,
    }
}

fn project(name: &str) -> (TempDir, PathBuf) {
    // Outside the checkout: tg does not start the checkout's own ast-grep for a project in it.
    let dir = tempfile::tempdir().unwrap();
    fs::create_dir(dir.path().join("src")).unwrap();
    let file = dir.path().join("src").join(name);
    fs::write(&file, SOURCE).unwrap();
    (dir, file)
}

fn tg(python_door: bool, cwd: &Path, args: &[&str], input: &str) -> Output {
    let mut command = if python_door {
        let mut command = Command::new(repo_python());
        command.args(["-m", "tensor_grep"]);
        command.env("TG_NATIVE_TG_BINARY", env!("CARGO_BIN_EXE_tg"));
        command
    } else {
        Command::new(env!("CARGO_BIN_EXE_tg"))
    };
    let mut child = command
        .args(args)
        .current_dir(long_path(cwd))
        .env("PYTHONPATH", repo_root().join("src"))
        .env("TG_SIDECAR_PYTHON", repo_python())
        .env_remove("VIRTUAL_ENV")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("tg must run");
    child.stdin.take().unwrap().write_all(input.as_bytes()).ok();
    child.wait_with_output().unwrap()
}

fn text(output: &Output) -> String {
    String::from_utf8_lossy(&output.stdout).into_owned() + &String::from_utf8_lossy(&output.stderr)
}

#[test]
fn a_single_typescript_file_is_applied_as_typescript() {
    for python_door in [false, true] {
        let (dir, file) = project("a.ts");
        let args = ["run", "--apply", "-p", "f($A)", "-r", "h($A)", "src/a.ts"];
        let output = tg(python_door, dir.path(), &args, "");
        assert_eq!(output.status.code(), Some(0), "{}", text(&output));
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            REWRITTEN,
            "{python_door}"
        );
    }
}

#[test]
fn diff_and_plan_show_the_one_edit() {
    for python_door in [false, true] {
        let (dir, _) = project("a.ts");
        let diff = ["run", "--diff", "-p", "f($A)", "-r", "h($A)", "src/a.ts"];
        let seen = text(&tg(python_door, dir.path(), &diff, ""));
        assert!(seen.contains("+const a = h(1);"), "{python_door}: {seen}");
        assert!(!seen.contains("h(2)"), "{python_door}: {seen}");

        let plan = ["run", "-p", "f($A)", "-r", "h($A)", "--json", "src/a.ts"];
        let seen = text(&tg(python_door, dir.path(), &plan, ""));
        let plan: serde_json::Value = serde_json::from_str(&seen).expect(&seen);
        assert_eq!(plan["edits"].as_array().unwrap().len(), 1, "{seen}");
    }
}

#[test]
fn interactive_applies_what_it_showed() {
    for python_door in [false, true] {
        let (dir, file) = project("a.ts");
        let args = ["run", "-i", "-p", "f($A)", "-r", "h($A)", "src/a.ts"];
        let output = tg(python_door, dir.path(), &args, "y\n");
        let seen = text(&output);
        assert!(seen.contains("1 matches"), "{python_door}: {seen}");
        let after = fs::read_to_string(&file).unwrap();
        assert!(
            after.contains("// see f(2)"),
            "{python_door}: {after}{seen}"
        );
        // Applying from the prompt off Windows needs the interactive-apply fix.
        if cfg!(windows) {
            assert_eq!(after, REWRITTEN, "{seen}");
        }
    }
}

#[test]
fn a_folder_is_read_as_python_and_says_so() {
    for python_door in [false, true] {
        let (dir, file) = project("a.ts");
        for args in [
            &["run", "-p", "f($A)", "src"][..],
            &["run", "-p", "f($A)", "-r", "h($A)", "src"],
            &["run", "--apply", "-p", "f($A)", "-r", "h($A)", "src"],
        ] {
            let seen = text(&tg(python_door, dir.path(), args, ""));
            // A search with no match is answered by the advisory that asks for --lang.
            let expected = if args.contains(&"-r") { NOTE } else { "--lang" };
            assert!(seen.contains(expected), "{python_door} {args:?}: {seen}");
            // One piece of advice, not the note and the advisory together.
            let advice = seen.matches(NOTE).count() + seen.matches("No --lang was passed").count();
            assert_eq!(advice, 1, "{python_door} {args:?}: {seen}");
        }
        assert_eq!(fs::read_to_string(&file).unwrap(), SOURCE);
    }
}

#[test]
fn a_single_file_of_another_language_is_named_as_assumed_python() {
    for python_door in [false, true] {
        for name in ["a.go", "noextension"] {
            let (dir, file) = project(name);
            fs::write(&file, "a = f(1)\n# see f(2)\n").unwrap();
            let target = format!("src/{name}");
            for flags in [&["--diff"][..], &["--apply"]] {
                let mut args = vec!["run", "-p", "f($A)", "-r", "h($A)"];
                args.extend_from_slice(flags);
                args.push(&target);
                let seen = text(&tg(python_door, dir.path(), &args, ""));
                assert_eq!(
                    seen.matches(NOTE).count(),
                    1,
                    "{python_door} {args:?}: {seen}"
                );
            }
        }
    }
}

#[test]
fn an_explicit_language_wins_over_the_extension() {
    for python_door in [false, true] {
        let (dir, file) = project("a.py");
        let args = [
            "run", "--lang", "ts", "--apply", "-p", "f($A)", "-r", "h($A)", "src/a.py",
        ];
        let output = tg(python_door, dir.path(), &args, "");
        assert_eq!(output.status.code(), Some(0), "{}", text(&output));
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            REWRITTEN,
            "{python_door}"
        );
        assert!(!text(&output).contains(NOTE));
    }
}
