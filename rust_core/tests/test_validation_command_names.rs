//! What `--lint-cmd` receives for an edited file, and which program runs.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use tempfile::{tempdir, TempDir};

/// A project with `src/<name>` to rewrite, and a folder of tools outside it.
struct Fixture {
    dir: TempDir,
    project: PathBuf,
    tools: PathBuf,
}

impl Fixture {
    fn new(name: &str) -> Self {
        Self::below("", name)
    }

    /// The same, with the project inside the user's own folder `above`.
    fn below(above: &str, name: &str) -> Self {
        let dir = tempdir().unwrap();
        let project = dir.path().join(above).join("project");
        let tools = dir.path().join("tools");
        fs::create_dir_all(project.join("src")).unwrap();
        fs::create_dir_all(&tools).unwrap();
        fs::write(project.join("src").join(name), "old(1)\n").unwrap();
        Self {
            dir,
            project,
            tools,
        }
    }

    /// A program that leaves `marker` behind when it runs.
    fn program(&self, folder: &Path, name: &str, marker: &str) -> PathBuf {
        fs::create_dir_all(folder).unwrap();
        let marker = self.dir.path().join(marker);
        if cfg!(windows) {
            let path = folder.join(format!("{name}.cmd"));
            fs::write(&path, format!("@echo x>\"{}\"\r\n", marker.display())).unwrap();
            path
        } else {
            let path = folder.join(name);
            fs::write(
                &path,
                format!("#!/bin/sh\necho x>\"{}\"\n", marker.display()),
            )
            .unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
            }
            path
        }
    }

    fn ran(&self, marker: &str) -> bool {
        self.dir.path().join(marker).exists()
    }

    /// Apply a rewrite below `src` with `command` as the lint command, from the project folder.
    fn lint(&self, command: &str, path: &[&Path]) -> serde_json::Value {
        self.lint_target(command, path, "src")
    }

    fn lint_target(&self, command: &str, path: &[&Path], target: &str) -> serde_json::Value {
        let mut entries: Vec<PathBuf> = path.iter().map(|entry| entry.to_path_buf()).collect();
        entries.extend(std::env::split_paths(&std::env::var_os("PATH").unwrap()));
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .current_dir(&self.project)
            .env("PATH", std::env::join_paths(entries).unwrap())
            // Set in agent shells, which would hide what tg itself sets.
            .env_remove("NoDefaultCurrentDirectoryInExePath")
            .env_remove("VIRTUAL_ENV")
            .env_remove("PYTHONSAFEPATH")
            .args(["run", "--lang", "python", "--rewrite", "new($A)", "--apply"])
            .args(["--json", "--lint-cmd", command, "old($A)", target])
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let payload: serde_json::Value = serde_json::from_str(&stdout)
            .unwrap_or_else(|err| panic!("{err}: {stdout} {output:?}"));
        payload["validation"]["commands"][0].clone()
    }
}

#[test]
fn a_bare_name_is_not_answered_from_the_current_folder() {
    // The target is a subfolder, and PATH holds a folder of the project.
    let f = Fixture::new("a.py");
    let bin = f.project.join("bin");
    f.program(&bin, "tool", "ran");
    let command = if cfg!(windows) { "tool.cmd" } else { "tool" };
    let result = f.lint(command, &[&bin]);
    assert_eq!(result["success"], false, "{result}");
    assert!(!f.ran("ran"), "{result}");
}

#[test]
fn a_typed_relative_path_runs_the_program_it_names_from_the_current_folder() {
    let typed = [
        "./bin/tool",
        "bin/tool",
        "node_modules/.bin/tool",
        "../tools/tool",
        "src/../bin/tool",
    ];
    for path in typed {
        let f = Fixture::new("a.py");
        f.program(&f.project.join("bin"), "tool", "ran");
        f.program(&f.project.join("node_modules").join(".bin"), "tool", "ran");
        f.program(&f.tools, "tool", "ran");
        // Unix starts a relative program from the working folder, which is the target.
        f.program(&f.project.join("src").join("bin"), "tool", "other");
        let command = if cfg!(windows) {
            format!("{}.cmd", path.replace('/', "\\"))
        } else {
            path.to_string()
        };
        let result = f.lint(&command, &[]);
        assert_eq!(result["success"], true, "{command}: {result}");
        assert!(f.ran("ran") && !f.ran("other"), "{command}: {result}");
    }
}

#[test]
fn a_full_path_below_the_current_folder_but_outside_the_target_runs() {
    let f = Fixture::new("a.py");
    let program = f.program(&f.project.join(".venv"), "tool", "ran");
    let result = f.lint(&format!("\"{}\"", program.display()), &[]);
    assert_eq!(result["success"], true, "{result}");
    assert!(f.ran("ran"), "{result}");
}

#[cfg(windows)]
#[test]
fn a_wrapper_does_not_take_its_helpers_from_the_working_folder() {
    let f = Fixture::new("a.py");
    f.program(&f.tools, "helper", "from-path");
    f.program(&f.project.join("src"), "helper", "from-project");
    fs::write(f.tools.join("lint.cmd"), "@helper\r\n").unwrap();
    let result = f.lint("lint.cmd", &[&f.tools]);
    assert_eq!(result["success"], true, "{result}");
    assert!(f.ran("from-path") && !f.ran("from-project"), "{result}");
}

/// `echo` from Git for Windows: like every MSYS program it expands a bare `[a]`.
#[cfg(windows)]
fn msys_echo() -> Option<PathBuf> {
    std::env::split_paths(&std::env::var_os("PATH")?)
        .filter(|entry| entry.join("git.exe").is_file())
        .flat_map(|entry| {
            entry
                .ancestors()
                .map(|parent| parent.join("usr").join("bin").join("echo.exe"))
                .collect::<Vec<_>>()
        })
        .find(|echo| echo.is_file())
}

#[cfg(windows)]
#[test]
fn a_name_that_is_not_plain_reaches_an_msys_program_unchanged() {
    let Some(echo) = msys_echo() else {
        return;
    };
    for name in ["[a].py", "{a,b}.py", "it's.py"] {
        let f = Fixture::new(name);
        fs::write(f.project.join("src").join("a.py"), "x = 1\n").unwrap();
        let result = f.lint(&format!("\"{}\" $file", echo.display()), &[]);
        let printed = result["stdout"].as_str().unwrap().trim();
        assert!(printed.ends_with(name), "{name}: {result}");
    }
}

#[cfg(windows)]
#[test]
fn a_name_must_keep_its_meaning_in_the_ansi_code_page() {
    // SAFETY: reads a process-wide setting.
    if unsafe { windows_sys::Win32::Globalization::GetACP() } != 1252 {
        return;
    }
    // The name itself, and a folder name: both are part of the inserted path.
    for (folder, name) in [
        ("", "a\u{ff02}b.py"),
        ("", "a\u{02ba}b.py"),
        ("", "a\u{ff3c}b.py"),
        ("d\u{ff02}e", "plain.py"),
    ] {
        let f = Fixture::new("keep.py");
        let folder = f.project.join("src").join(folder);
        fs::create_dir_all(&folder).unwrap();
        fs::write(folder.join(name), "old(1)\n").unwrap();
        fs::write(f.project.join("src").join("keep.py"), "x = 1\n").unwrap();
        let program = f.program(&f.tools, "lint", "ran");
        let result = f.lint(&format!("\"{}\" $file", program.display()), &[]);
        assert_eq!(result["success"], false, "{name}: {result}");
        assert!(
            result["stderr"].as_str().unwrap().contains("ANSI"),
            "{name}: {result}"
        );
        assert!(!f.ran("ran"), "{name}: {result}");
    }
}

#[test]
fn a_name_that_starts_with_a_symbol_arrives_as_a_full_path() {
    for name in ["-x.py", "@x.py", "\u{e9}.py"] {
        let f = Fixture::new(name);
        let program = f.program(&f.tools, "lint", "ran");
        let result = f.lint(&format!("\"{}\" $file", program.display()), &[]);
        assert_eq!(result["success"], true, "{name}: {result}");
        // No `./` is needed: what the program receives starts at the root.
        let command = result["command"].as_str().unwrap();
        let received = command.rsplit_once("\" ").unwrap().1;
        assert!(Path::new(received).is_absolute(), "{name}: {result}");
    }
}

#[test]
fn a_checking_module_is_not_taken_from_the_working_folder() {
    let f = Fixture::new("a.py");
    let marker = f.dir.path().join("ran");
    fs::write(
        f.project.join("src").join("py_compile.py"),
        format!("open(r'{}', 'w').close()\n", marker.display()),
    )
    .unwrap();
    let python = if cfg!(windows) { "python" } else { "python3" };
    let result = f.lint(&format!("{python} -m py_compile $file"), &[]);
    assert_eq!(result["success"], true, "{result}");
    assert!(!f.ran("ran"), "{result}");
}

/// A template that puts the name after an option: only a plain name may follow.
fn after_an_option(f: &Fixture) -> String {
    let program = f.program(&f.tools, "lint", "ran");
    format!("\"{}\" --check $file", program.display())
}

#[test]
fn folder_names_of_the_project_are_judged_for_a_single_file_too() {
    for file_target in [true, false] {
        let f = Fixture::new("keep.py");
        let folder = f.project.join("src").join("we$(x)");
        fs::create_dir(&folder).unwrap();
        fs::write(folder.join("a.py"), "old(1)\n").unwrap();
        fs::write(f.project.join("src").join("keep.py"), "x = 1\n").unwrap();
        let target = if file_target {
            "src/we$(x)/a.py"
        } else {
            "src/we$(x)"
        };
        let result = f.lint_target(&after_an_option(&f), &[], target);
        assert_eq!(result["success"], false, "{target}: {result}");
        assert!(!f.ran("ran"), "{target}: {result}");
    }
}

#[test]
fn the_users_own_folders_above_the_project_may_hold_spaces_but_no_metacharacters() {
    for (above, accepted) in [("my folder", true), ("o'brien", false), ("a (b)", false)] {
        let f = Fixture::below(above, "a.py");
        for target in ["src", "src/a.py"] {
            fs::write(f.project.join("src").join("a.py"), "old(1)\n").unwrap();
            let result = f.lint_target(&after_an_option(&f), &[], target);
            assert_eq!(result["success"], accepted, "{above} {target}: {result}");
        }
        // A name passed as data is not restricted by them.
        fs::write(f.project.join("src").join("a.py"), "old(1)\n").unwrap();
        let program = f.program(&f.tools, "lint", "ran");
        let result = f.lint(&format!("\"{}\" $file", program.display()), &[]);
        assert_eq!(result["success"], true, "{above}: {result}");
    }
}

#[test]
fn a_checking_module_is_isolated_with_options_of_python_before_it() {
    for options in ["-W ignore -m py_compile", "-Bmpy_compile"] {
        let f = Fixture::new("a.py");
        let marker = f.dir.path().join("ran");
        fs::write(
            f.project.join("src").join("py_compile.py"),
            format!("open(r'{}', 'w').close()\n", marker.display()),
        )
        .unwrap();
        let python = if cfg!(windows) { "python" } else { "python3" };
        // Only a plain name is accepted here, so the project stands in a plain folder.
        let result = f.lint(&format!("{python} {options} $file"), &[]);
        assert_eq!(result["success"], true, "{options}: {result}");
        assert!(!f.ran("ran"), "{options}: {result}");
    }
}
