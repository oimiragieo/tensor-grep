//! Native `tg` must not start `python` or a validation command that the repository supplies.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use tempfile::{tempdir, TempDir};

/// A stand-in program: it appends its own name and `PYTHONPATH` to `TG_TEST_MARKER`.
const STUB: &str = r#"
use std::io::Write;
fn main() {
    let exe = std::env::current_exe().expect("own path");
    let name = exe.file_stem().expect("own name").to_string_lossy().into_owned();
    let path = std::env::var("PYTHONPATH").unwrap_or_default();
    let marker = std::env::var_os("TG_TEST_MARKER").expect("TG_TEST_MARKER");
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(marker)
        .expect("open marker");
    writeln!(file, "{name} PYTHONPATH={path}").expect("write marker");
}
"#;

const SCRIPTS: &str = if cfg!(windows) { "Scripts" } else { "bin" };

fn exe(name: &str) -> String {
    format!("{name}{}", std::env::consts::EXE_SUFFIX)
}

/// A hard link, where the file system allows one: a test that writes an executable while another
/// starts a process can leave Linux unable to run it ("text file busy").
fn place(source: &Path, destination: &Path) {
    let _ = fs::remove_file(destination);
    if fs::hard_link(source, destination).is_err() {
        fs::copy(source, destination).unwrap();
    }
}

struct Fixture {
    dir: TempDir,
    repo: PathBuf,
    stub: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        let dir = tempdir().unwrap();
        let source = dir.path().join("stub.rs");
        let stub = dir.path().join(exe("stub"));
        fs::write(&source, STUB).unwrap();
        let status = Command::new(option_env!("RUSTC").unwrap_or("rustc"))
            .arg(&source)
            .arg("-o")
            .arg(&stub)
            .status()
            .expect("rustc must run");
        assert!(status.success(), "could not build the stand-in program");
        let repo = dir.path().join("repo");
        fs::create_dir_all(repo.join(".git")).unwrap();
        Self { dir, repo, stub }
    }

    /// The stand-in as `name` in `directory`.
    fn plant(&self, directory: &Path, name: &str) -> PathBuf {
        fs::create_dir_all(directory).unwrap();
        let planted = directory.join(exe(name));
        place(&self.stub, &planted);
        planted
    }

    /// A copy of the built `tg` in `directory`.
    fn install(&self, directory: &Path) -> PathBuf {
        fs::create_dir_all(directory).unwrap();
        let tg = directory.join(exe("tg"));
        place(Path::new(env!("CARGO_BIN_EXE_tg")), &tg);
        tg
    }

    /// What the stand-ins recorded since the last call.
    fn ran(&self) -> String {
        let marker = self.dir.path().join("marker");
        let seen = fs::read_to_string(&marker).unwrap_or_default();
        let _ = fs::remove_file(marker);
        seen
    }

    fn command(&self, tg: &Path, cwd: &Path, path: &[PathBuf]) -> Command {
        let mut command = Command::new(tg);
        command
            .current_dir(cwd)
            .env("PATH", std::env::join_paths(path).unwrap())
            .env("TG_TEST_MARKER", self.dir.path().join("marker"));
        for name in [
            "NoDefaultCurrentDirectoryInExePath",
            "PYTHONPATH",
            "TG_SIDECAR_PYTHON",
            "VIRTUAL_ENV",
        ] {
            command.env_remove(name);
        }
        command
    }
}

/// `tg defs` is answered by Python, so it reaches the interpreter lookup.
fn defs(f: &Fixture, tg: &Path, cwd: &Path, path: &[PathBuf], root: &Path) -> String {
    let output = f
        .command(tg, cwd, path)
        .arg("defs")
        .arg(root)
        .arg("Name")
        .output()
        .expect("tg must run");
    f.ran() + &String::from_utf8_lossy(&output.stderr)
}

#[test]
fn a_python_in_a_folder_above_tg_is_never_started() {
    let f = Fixture::new();
    f.plant(&f.repo, "python");
    let scripts = f.repo.join(".venv").join(SCRIPTS);
    let tg = f.install(&scripts);
    let seen = defs(&f, &tg, &f.repo, &[], Path::new("."));
    assert!(!seen.contains("python PYTHONPATH="), "{seen}");

    // Positive control: the environment's own interpreter beside `tg` is used.
    f.plant(&scripts, "python");
    let seen = defs(&f, &tg, &f.repo, &[], Path::new("."));
    assert!(seen.contains("python PYTHONPATH="), "{seen}");
}

#[test]
fn a_project_python_is_used_only_when_its_environment_is_activated() {
    let f = Fixture::new();
    let venv = f.repo.join(".venv");
    let scripts = venv.join(SCRIPTS);
    f.plant(&scripts, "python");
    let tg = f.install(&f.dir.path().join("app"));
    let path = [scripts];
    let seen = defs(&f, &tg, &f.repo, &path, Path::new("."));
    assert!(!seen.contains("python PYTHONPATH="), "{seen}");

    let output = f
        .command(&tg, &f.repo, &path)
        .env("VIRTUAL_ENV", &venv)
        .args(["defs", ".", "Name"])
        .output()
        .expect("tg must run");
    let seen = f.ran();
    assert!(seen.contains("python PYTHONPATH="), "{seen} {output:?}");
}

#[test]
fn a_python_from_the_searched_repository_on_path_is_never_started() {
    let f = Fixture::new();
    f.plant(&f.repo.join("tools"), "python");
    let tg = f.install(&f.dir.path().join("app"));
    let tools = [f.repo.join("tools")];
    let elsewhere = f.dir.path().join("elsewhere");
    fs::create_dir(&elsewhere).unwrap();
    let file = f.repo.join("app.py");
    fs::write(&file, "x = 1\n").unwrap();
    for (cwd, root) in [
        (&f.repo, Path::new(".")),
        (&elsewhere, f.repo.as_path()),
        (&elsewhere, file.as_path()),
    ] {
        let seen = defs(&f, &tg, cwd, &tools, root);
        assert!(!seen.contains("python PYTHONPATH="), "{cwd:?}: {seen}");
    }

    let installed = f.dir.path().join("installed");
    f.plant(&installed, "python");
    let seen = defs(&f, &tg, &f.repo, &[installed], Path::new("."));
    assert!(seen.contains("python PYTHONPATH="), "{seen}");
}

#[test]
fn a_gpu_search_never_starts_a_python_from_the_searched_repository() {
    let f = Fixture::new();
    let tg = f.install(&f.dir.path().join("app"));
    let elsewhere = f.dir.path().join("elsewhere");
    fs::create_dir(&elsewhere).unwrap();
    // Without CUDA, only a configured sidecar is used for a GPU search.
    let script = f.dir.path().join("sidecar.py");
    fs::write(&script, "").unwrap();
    let gpu = |path: &Path| {
        let output = f
            .command(&tg, &elsewhere, &[path.to_path_buf()])
            .env("TG_SIDECAR_SCRIPT", &script)
            .args(["search", "--gpu-device-ids", "0", "needle"])
            .arg(&f.repo)
            .output()
            .expect("tg must run");
        f.ran() + &String::from_utf8_lossy(&output.stderr)
    };
    let tools = f.repo.join("tools");
    f.plant(&tools, "python");
    let seen = gpu(&tools);
    assert!(!seen.contains("python PYTHONPATH="), "{seen}");

    // Positive control.
    let installed = f.dir.path().join("installed");
    f.plant(&installed, "python");
    let seen = gpu(&installed);
    assert!(seen.contains("python PYTHONPATH="), "{seen}");
}

#[test]
fn a_bare_sidecar_python_is_looked_up_like_any_other() {
    let f = Fixture::new();
    let tg = f.install(&f.dir.path().join("app"));
    let run = |name: &str, path: &Path| {
        let output = f
            .command(&tg, &f.repo, &[path.to_path_buf()])
            .env("TG_SIDECAR_PYTHON", name)
            .args(["defs", ".", "Name"])
            .output()
            .expect("tg must run");
        f.ran() + &String::from_utf8_lossy(&output.stderr)
    };
    f.plant(&f.repo, "python");
    let tools = f.repo.join("tools");
    f.plant(&tools, "python");
    let seen = run(&exe("python"), &tools);
    assert!(!seen.contains("python PYTHONPATH="), "{seen}");

    let installed = f.dir.path().join("installed");
    f.plant(&installed, "mypython");
    let seen = run("mypython", &installed);
    assert!(seen.contains("mypython PYTHONPATH="), "{seen}");
}

#[test]
fn a_repository_named_after_an_equals_sign_counts_as_searched() {
    let f = Fixture::new();
    let tg = f.install(&f.dir.path().join("app"));
    let elsewhere = f.dir.path().join("elsewhere");
    fs::create_dir(&elsewhere).unwrap();
    let diff = |path: &Path| {
        let output = f
            .command(&tg, &elsewhere, &[path.to_path_buf()])
            .args(["diff-impact", "HEAD~1"])
            .arg(format!("--path={}", f.repo.display()))
            .output()
            .expect("tg must run");
        f.ran() + &String::from_utf8_lossy(&output.stderr)
    };
    let tools = f.repo.join("tools");
    f.plant(&tools, "python");
    let seen = diff(&tools);
    assert!(!seen.contains("python PYTHONPATH="), "{seen}");

    // Positive control.
    let installed = f.dir.path().join("installed");
    f.plant(&installed, "python");
    let seen = diff(&installed);
    assert!(seen.contains("python PYTHONPATH="), "{seen}");
}

/// pyenv-win keeps a shell script named `python` in a folder on `PATH`.
#[cfg(windows)]
#[test]
fn a_script_named_python_does_not_shadow_python_exe() {
    let f = Fixture::new();
    let tg = f.install(&f.dir.path().join("app"));
    let shims = f.dir.path().join("shims");
    fs::create_dir(&shims).unwrap();
    fs::write(shims.join("python"), "#!/bin/sh\n").unwrap();
    let installed = f.dir.path().join("installed");
    f.plant(&installed, "python");
    let seen = defs(&f, &tg, &f.repo, &[shims, installed], Path::new("."));
    assert!(seen.contains("python PYTHONPATH="), "{seen}");
}

/// `tg <args>` from outside the repository: a `python` on `PATH` inside the repository must not
/// start, and one installed elsewhere must.
fn repository_named_by(f: &Fixture, args: &[&str]) {
    let tg = f.install(&f.dir.path().join("app"));
    let elsewhere = f.dir.path().join("elsewhere");
    fs::create_dir_all(&elsewhere).unwrap();
    let run = |path: PathBuf| {
        let output = f
            .command(&tg, &elsewhere, &[path])
            .args(args)
            .output()
            .expect("tg must run");
        f.ran() + &String::from_utf8_lossy(&output.stderr)
    };
    let tools = f.repo.join("tools");
    f.plant(&tools, "python");
    let seen = run(tools);
    assert!(!seen.contains("python PYTHONPATH="), "{args:?}: {seen}");

    // Positive control.
    let installed = f.dir.path().join("installed");
    f.plant(&installed, "python");
    let seen = run(installed);
    assert!(seen.contains("python PYTHONPATH="), "{args:?}: {seen}");
}

#[test]
fn a_repository_named_after_the_end_of_options_counts_as_searched() {
    let f = Fixture::new();
    let repo = f.repo.to_str().unwrap().to_string();
    repository_named_by(&f, &["search", "--no-hidden", "--", "-e", &repo]);
}

#[test]
fn a_file_attached_to_a_short_option_counts_as_searched() {
    let f = Fixture::new();
    let config = f.repo.join("sgconfig.yml");
    fs::write(&config, "ruleDirs: []\n").unwrap();
    let attached = format!("-c{}", config.display());
    repository_named_by(&f, &["scan", &attached]);
}

#[cfg(windows)]
#[test]
fn a_repository_spelled_with_the_extended_prefix_counts_as_searched() {
    let f = Fixture::new();
    let repo = format!(r"\\?\{}", f.repo.display());
    repository_named_by(&f, &["defs", &repo, "Name"]);
}

#[cfg(unix)]
#[test]
fn a_repository_spelled_with_two_slashes_counts_as_searched() {
    let f = Fixture::new();
    let repo = format!("/{}", f.repo.display());
    repository_named_by(&f, &["defs", &repo, "Name"]);
}

#[test]
fn the_managed_and_developer_layouts_still_find_their_python() {
    let f = Fixture::new();
    let managed = f.dir.path().join(".tensor-grep");
    let checkout = f.dir.path().join("checkout");
    for (root, bin) in [
        (&managed, managed.join("bin")),
        (
            &checkout,
            checkout.join("rust_core").join("target").join("debug"),
        ),
    ] {
        f.plant(&root.join(".venv").join(SCRIPTS), "python");
        let tg = f.install(&bin);
        let seen = defs(&f, &tg, &f.repo, &[], Path::new("."));
        assert!(seen.contains("python PYTHONPATH="), "{bin:?}: {seen}");
    }
}

/// The `PYTHONPATH` that a `tg` in `bin` gives its interpreter.
fn python_path_given_by(f: &Fixture, bin: &Path) -> String {
    let python = f.plant(&f.dir.path().join("installed"), "python");
    let tg = f.install(bin);
    let output = f
        .command(&tg, &f.repo, &[])
        .env("TG_SIDECAR_PYTHON", python)
        .args(["defs", ".", "Name"])
        .output()
        .expect("tg must run");
    let seen = f.ran();
    assert!(seen.contains("python PYTHONPATH="), "{seen} {output:?}");
    seen
}

#[test]
fn a_source_folder_above_tg_is_not_put_on_pythonpath() {
    let f = Fixture::new();
    fs::create_dir_all(f.repo.join("src").join("tensor_grep")).unwrap();
    let seen = python_path_given_by(&f, &f.repo.join(".venv").join(SCRIPTS));
    assert!(!seen.contains("src"), "{seen}");
}

#[test]
fn a_developer_build_still_imports_its_own_source() {
    let f = Fixture::new();
    fs::create_dir_all(f.repo.join("src").join("tensor_grep")).unwrap();
    let seen = python_path_given_by(&f, &f.repo.join("rust_core").join("target").join("debug"));
    assert!(seen.contains("src"), "{seen}");
}

/// Rewrite `app.py` with a validation command, from the repository's root.
fn apply(f: &Fixture, flag: &str, command: &str, path: &[PathBuf], venv: Option<&Path>) -> String {
    fs::write(f.repo.join("app.py"), "old(1)\n").unwrap();
    let mut tg = f.command(Path::new(env!("CARGO_BIN_EXE_tg")), &f.repo, path);
    if let Some(venv) = venv {
        tg.env("VIRTUAL_ENV", venv);
    }
    let output: Output = tg
        .args([
            "run",
            "--lang",
            "python",
            "--rewrite",
            "new($A)",
            "--apply",
            "--json",
        ])
        .args([flag, command, "old($A)", "."])
        .output()
        .expect("tg must run");
    f.ran() + &String::from_utf8_lossy(&output.stdout) + &String::from_utf8_lossy(&output.stderr)
}

const RAN: &str = "lint PYTHONPATH=";

#[test]
fn a_bare_validation_command_is_never_taken_from_the_target_repository() {
    let f = Fixture::new();
    f.plant(&f.repo, "lint");
    f.plant(&f.repo.join("tools"), "lint");
    for flag in ["--lint-cmd", "--test-cmd"] {
        let seen = apply(&f, flag, "lint", &[f.repo.join("tools")], None);
        assert!(!seen.contains(RAN), "{flag}: {seen}");
        assert!(seen.contains("inside the repository"), "{flag}: {seen}");
    }

    // Positive control.
    let installed = f.dir.path().join("installed");
    f.plant(&installed, "lint");
    let seen = apply(&f, "--lint-cmd", "lint", &[installed], None);
    assert!(seen.contains(RAN), "{seen}");
}

#[test]
fn a_typed_path_runs() {
    let f = Fixture::new();
    f.plant(&f.repo.join("tools"), "lint");
    let typed = format!("./tools/{}", exe("lint"));
    let seen = apply(&f, "--lint-cmd", &typed, &[], None);
    assert!(seen.contains(RAN), "{seen}");
}

#[test]
fn a_project_environment_is_trusted_only_when_activated() {
    let f = Fixture::new();
    let venv = f.repo.join(".venv");
    let scripts = venv.join(SCRIPTS);
    f.plant(&scripts, "lint");
    let path = [scripts];
    let seen = apply(&f, "--lint-cmd", "lint", &path, None);
    assert!(!seen.contains(RAN), "{seen}");
    let seen = apply(&f, "--lint-cmd", "lint", &path, Some(&venv));
    assert!(seen.contains(RAN), "{seen}");
}

/// Rewrite the file `name` with `--lint-cmd command`, with `tools` and System32 on `PATH`.
#[cfg(windows)]
fn lint_apply(f: &Fixture, tools: &[PathBuf], command: &str, name: &str) -> String {
    let system = PathBuf::from(std::env::var_os("SystemRoot").unwrap()).join("System32");
    let path: Vec<PathBuf> = tools.iter().cloned().chain([system]).collect();
    fs::write(f.repo.join(name), "old(1)\n").unwrap();
    let output = f
        .command(Path::new(env!("CARGO_BIN_EXE_tg")), &f.repo, &path)
        .args([
            "run",
            "--lang",
            "python",
            "--rewrite",
            "new($A)",
            "--apply",
            "--json",
        ])
        .args(["--lint-cmd", command, "old($A)", name])
        .output()
        .expect("tg must run");
    String::from_utf8_lossy(&output.stdout).into_owned()
}

#[cfg(windows)]
#[test]
fn a_batch_file_named_as_the_program_follows_the_same_rule() {
    let f = Fixture::new();
    let tools = f.dir.path().join("tools");
    fs::create_dir(&tools).unwrap();
    for script in ["lint.cmd", "lint.bat"] {
        fs::write(tools.join(script), "@echo off\r\necho got %*\r\n").unwrap();
    }
    for script in ["lint.cmd", "lint.bat"] {
        let command = format!("{script} {{file}}");
        let lint = |name: &str| lint_apply(&f, std::slice::from_ref(&tools), &command, name);
        for name in ["a&ver&.py", "a%OS%.py", "a!b.py"] {
            let seen = lint(name);
            assert!(
                seen.contains("runs through cmd.exe"),
                "{script} {name}: {seen}"
            );
            assert!(
                seen.contains(&format!("{name}'")),
                "{script} {name}: {seen}"
            );
            assert!(!seen.contains("got "), "{script} {name}: {seen}");
        }
        let seen = lint("two words.py");
        assert!(
            seen.contains("got ") && seen.contains("two words.py"),
            "{script}: {seen}"
        );
        assert!(!seen.contains("runs through cmd.exe"), "{script}: {seen}");
    }
}

#[cfg(windows)]
#[test]
fn a_file_name_a_batch_command_cannot_take_is_refused() {
    let f = Fixture::new();
    let lint = |name: &str| lint_apply(&f, &[], "cmd /c echo got {file}", name);

    let seen = lint("a&ver&.py");
    assert!(!seen.contains("Microsoft Windows"), "{seen}");
    assert!(seen.contains("runs through cmd.exe"), "{seen}");
    assert!(seen.contains("a&ver&.py'"), "{seen}");

    // Names with spaces keep working.
    let seen = lint("two words.py");
    assert!(
        seen.contains("got ") && seen.contains("two words.py"),
        "{seen}"
    );
    assert!(!seen.contains("runs through cmd.exe"), "{seen}");
}

#[cfg(windows)]
#[test]
fn a_checkout_below_a_folder_with_an_ampersand_keeps_its_batch_linter() {
    let mut f = Fixture::new();
    f.repo = f.dir.path().join("R&D").join("checkout");
    fs::create_dir_all(f.repo.join(".git")).unwrap();
    let tools = [f.dir.path().join("tools")];
    fs::create_dir(&tools[0]).unwrap();
    fs::write(tools[0].join("lint.cmd"), "@echo off\r\necho got %*\r\n").unwrap();
    let seen = lint_apply(&f, &tools, "lint.cmd {file}", "x.py");
    assert!(seen.contains("got "), "{seen}");
    assert!(!seen.contains("runs through cmd.exe"), "{seen}");

    // Below the checkout the rule still holds, and `cmd /c` gets the whole path as it is.
    let seen = lint_apply(&f, &tools, "lint.cmd {file}", "a&b.py");
    assert!(seen.contains("runs through cmd.exe"), "{seen}");
    let seen = lint_apply(&f, &[], "cmd /c echo got {file}", "x.py");
    assert!(seen.contains("runs through cmd.exe"), "{seen}");
}

#[cfg(windows)]
#[test]
fn a_link_named_as_a_batch_file_follows_the_same_rule() {
    let f = Fixture::new();
    let tools = [f.dir.path().join("tools")];
    fs::create_dir(&tools[0]).unwrap();
    let real = tools[0].join("real.txt");
    fs::write(&real, "@echo off\r\necho got %*\r\n").unwrap();
    std::os::windows::fs::symlink_file(&real, tools[0].join("link.cmd")).unwrap();
    let seen = lint_apply(&f, &tools, "link.cmd {file}", "a&b.py");
    assert!(seen.contains("runs through cmd.exe"), "{seen}");
}

#[cfg(windows)]
#[test]
fn a_refusal_gives_its_reason_without_json() {
    let f = Fixture::new();
    let system = PathBuf::from(std::env::var_os("SystemRoot").unwrap()).join("System32");
    fs::write(f.repo.join("a&b.py"), "old(1)\n").unwrap();
    let output = f
        .command(Path::new(env!("CARGO_BIN_EXE_tg")), &f.repo, &[system])
        .args(["run", "--lang", "python", "--rewrite", "new($A)", "--apply"])
        .args(["--lint-cmd", "cmd /c echo got {file}", "old($A)", "a&b.py"])
        .output()
        .expect("tg must run");
    let seen = String::from_utf8_lossy(&output.stderr);
    assert!(seen.contains("(no exit code): "), "{output:?}");
    assert!(seen.contains("runs through cmd.exe"), "{output:?}");
}

/// Commands in a policy file are run by Python under its own rule, never by native `tg`.
#[test]
fn native_tg_never_runs_a_command_from_a_policy_file() {
    let f = Fixture::new();
    f.plant(&f.repo.join("tools"), "lint");
    let policy = r#"{"version":1,"lint_cmd":"lint","test_cmd":null,"ruleset_scan":null,"on_failure":"warn"}"#;
    fs::write(f.repo.join("policy.json"), policy).unwrap();
    let seen = apply(&f, "--policy", "policy.json", &[f.repo.join("tools")], None);
    assert!(!seen.contains(RAN), "{seen}");
}
