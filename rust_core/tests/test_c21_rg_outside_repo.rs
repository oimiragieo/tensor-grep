//! `tg` must not run an `rg` supplied by the directory it is searching.

use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use tempfile::{tempdir, TempDir};

/// A stand-in `rg` that only appends to the file named by `TG_TEST_MARKER`.
const STUB: &str = r#"
use std::io::Write;
fn main() {
    let marker = std::env::var_os("TG_TEST_MARKER").expect("TG_TEST_MARKER");
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(marker)
        .expect("open marker");
    writeln!(file, "ran").expect("write marker");
}
"#;

const RG: &str = if cfg!(windows) { "rg.exe" } else { "rg" };

struct Fixture {
    dir: TempDir,
    repo: PathBuf,
    stub: PathBuf,
}

impl Fixture {
    /// A repository with the stand-in planted at its root and in `tools`.
    fn new() -> Self {
        let dir = tempdir().unwrap();
        let source = dir.path().join("stub.rs");
        let stub = dir.path().join(RG);
        fs::write(&source, STUB).unwrap();
        let status = Command::new(option_env!("RUSTC").unwrap_or("rustc"))
            .arg(&source)
            .arg("-o")
            .arg(&stub)
            .status()
            .expect("rustc must run");
        assert!(status.success(), "could not build the stand-in rg");
        let repo = dir.path().join("repo");
        fs::create_dir_all(repo.join(".git")).unwrap();
        fs::write(repo.join("app.txt"), "needle\n").unwrap();
        let fixture = Self { dir, repo, stub };
        fixture.plant(&fixture.repo);
        fixture.plant(&fixture.repo.join("tools"));
        fixture
    }

    fn plant(&self, directory: &Path) {
        fs::create_dir_all(directory).unwrap();
        fs::copy(&self.stub, directory.join(RG)).unwrap();
    }

    fn marker(&self) -> PathBuf {
        self.dir.path().join("marker")
    }

    fn command(&self, tg: &Path, cwd: &Path, path: &[OsString]) -> Command {
        let mut command = Command::new(tg);
        command
            .current_dir(cwd)
            .env("PATH", std::env::join_paths(path).unwrap())
            .env("TG_TEST_MARKER", self.marker());
        // Agent shells may set the first, which would hide a current-directory lookup.
        for name in [
            "NoDefaultCurrentDirectoryInExePath",
            "TG_RG_PATH",
            "TG_RG_BINARY",
            "TG_DISABLE_RG",
            "RIPGREP_CONFIG_PATH",
        ] {
            command.env_remove(name);
        }
        command
    }

    /// `--column` needs rg, so this reaches the lookup.
    fn search(&self, cwd: &Path, path: &[OsString], root: &Path) -> Output {
        self.command(Path::new(env!("CARGO_BIN_EXE_tg")), cwd, path)
            .args(["search", "--column", "needle"])
            .arg(root)
            .output()
            .expect("tg must run")
    }

    fn assert_not_run(&self, cwd: &Path, path: &[OsString], root: &Path) {
        let output = self.search(cwd, path, root);
        assert!(
            !self.marker().exists(),
            "the repository's rg ran: cwd={cwd:?} PATH={path:?} root={root:?} stderr={}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[test]
fn positive_control_an_rg_outside_the_repository_runs() {
    let f = Fixture::new();
    let installed = f.dir.path().join("installed");
    f.plant(&installed);
    f.search(&f.repo, &[installed.into()], Path::new("."));
    assert!(f.marker().exists(), "the harness cannot see rg run");

    // The repository one stands in is not distrusted while searching somewhere else.
    fs::remove_file(f.marker()).unwrap();
    let elsewhere = f.dir.path().join("elsewhere");
    fs::create_dir(&elsewhere).unwrap();
    f.search(&f.repo, &[f.repo.join("tools").into()], &elsewhere);
    assert!(f.marker().exists(), "rg of an unrelated current repository");
}

#[test]
fn rg_from_the_current_repository_is_never_run() {
    let f = Fixture::new();
    for entry in [
        OsString::from("."),
        OsString::from(""),
        OsString::from("tools"),
        f.repo.clone().into_os_string(),
        f.repo.join("tools").into_os_string(),
    ] {
        f.assert_not_run(&f.repo, &[entry], Path::new("."));
    }
    let output = f.search(&f.repo, &[".".into()], Path::new("."));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("ignored rg at"), "{stderr}");
    // From a subdirectory the whole working tree is still off limits.
    let sub = f.repo.join("src");
    fs::create_dir(&sub).unwrap();
    f.assert_not_run(&sub, &[f.repo.join("tools").into()], Path::new("."));
    // Plain search still answers when the only rg is the repository's.
    let output = f
        .command(
            Path::new(env!("CARGO_BIN_EXE_tg")),
            &f.repo,
            &[".".into(), f.repo.clone().into()],
        )
        .args(["search", "needle", "."])
        .output()
        .unwrap();
    assert!(!f.marker().exists());
    assert!(String::from_utf8_lossy(&output.stdout).contains("needle"));
}
