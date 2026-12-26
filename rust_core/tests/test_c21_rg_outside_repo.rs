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
        place(&self.stub, &directory.join(RG));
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

#[test]
fn rg_from_a_searched_repository_elsewhere_is_never_run() {
    let f = Fixture::new();
    let elsewhere = f.dir.path().join("elsewhere");
    fs::create_dir(&elsewhere).unwrap();
    f.assert_not_run(&elsewhere, &[f.repo.join("tools").into()], &f.repo);
    f.assert_not_run(
        &elsewhere,
        &[f.repo.join("tools").into()],
        &f.repo.join("app.txt"),
    );
}

#[test]
fn a_jj_repository_without_git_is_a_working_tree() {
    let f = Fixture::new();
    fs::rename(f.repo.join(".git"), f.repo.join(".jj")).unwrap();
    let sub = f.repo.join("src");
    fs::create_dir(&sub).unwrap();
    // Only the tree marker puts `tools` off limits from a sibling directory.
    f.assert_not_run(&sub, &[f.repo.join("tools").into()], Path::new("."));
}

fn link_directory(target: &Path, link: &Path) {
    #[cfg(windows)]
    {
        let status = Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(link)
            .arg(target)
            .status()
            .unwrap();
        assert!(status.success(), "mklink /J failed");
    }
    #[cfg(unix)]
    std::os::unix::fs::symlink(target, link).unwrap();
}

#[test]
fn links_do_not_hide_that_rg_is_inside_the_repository() {
    let f = Fixture::new();
    let link = f.dir.path().join("link");
    link_directory(&f.repo, &link);
    // The current directory is a link; PATH names the real one, and the reverse.
    f.assert_not_run(&link, &[f.repo.join("tools").into()], Path::new("."));
    f.assert_not_run(&f.repo, &[link.join("tools").into()], Path::new("."));
    // A link outside the repository that leads into it.
    let into = f.dir.path().join("into");
    link_directory(&f.repo.join("tools"), &into);
    f.assert_not_run(&f.repo, &[into.into()], Path::new("."));
}

#[cfg(windows)]
#[test]
fn windows_spellings_of_the_repository_are_recognised() {
    let f = Fixture::new();
    let tools = f.repo.join("tools");
    let upper = OsString::from(tools.to_str().unwrap().to_uppercase());
    f.assert_not_run(&f.repo, &[upper], Path::new("."));
    let verbatim = tools.canonicalize().unwrap();
    f.assert_not_run(&f.repo, &[verbatim.into()], Path::new("."));
}

/// `path` as `localhost\C$\...`, without the leading slashes.
#[cfg(windows)]
fn admin_share_of(path: &Path) -> String {
    let local = path.canonicalize().unwrap();
    let local = local.to_str().unwrap().strip_prefix(r"\\?\").unwrap();
    format!(r"localhost\{}$\{}", &local[..1], &local[3..])
}

/// A drive letter mapped to a share for as long as the value lives.
#[cfg(windows)]
struct MappedDrive(String);

#[cfg(windows)]
impl Drop for MappedDrive {
    fn drop(&mut self) {
        let _ = Command::new("net")
            .args(["use", &self.0, "/delete", "/y"])
            .status();
    }
}

/// Maps a free letter to the admin share and returns `directory` as seen through it.
#[cfg(windows)]
fn through_mapped_drive(directory: &Path) -> (MappedDrive, PathBuf) {
    let share = admin_share_of(directory);
    let mut parts = share.splitn(3, '\\');
    let (host, admin, rest) = (
        parts.next().unwrap(),
        parts.next().unwrap(),
        parts.next().unwrap(),
    );
    let letter = ('H'..='Y')
        .rev()
        .find(|letter| !Path::new(&format!(r"{letter}:\")).exists())
        .expect("a free drive letter");
    let drive = format!("{letter}:");
    let status = Command::new("net")
        .args([
            "use",
            &drive,
            &format!(r"\\{host}\{admin}"),
            "/persistent:no",
        ])
        .status()
        .unwrap();
    assert!(status.success(), "net use failed");
    let through = PathBuf::from(format!(r"{drive}\{rest}"));
    (MappedDrive(drive), through)
}

#[cfg(windows)]
#[test]
fn a_mapped_drive_supplies_rg_but_the_repository_on_it_does_not() {
    let f = Fixture::new();
    f.plant(&f.dir.path().join("installed"));
    let (_drive, root) = through_mapped_drive(f.dir.path());
    let installed = root.join("installed").into_os_string();
    f.search(&f.repo, &[installed], Path::new("."));
    assert!(f.marker().exists(), "rg on a mapped drive must run");
    fs::remove_file(f.marker()).unwrap();
    let repo = root.join("repo");
    f.assert_not_run(&repo, &[repo.join("tools").into()], Path::new("."));
    // Documented in CONTRACTS.md, pinned rather than wanted: a drive mapped to this computer
    // is not seen as the same place as the repository's `C:\` path.
    f.search(&f.repo, &[repo.join("tools").into()], Path::new("."));
    assert!(f.marker().exists(), "the documented loopback mapping");
}

#[cfg(windows)]
#[test]
fn a_local_link_to_a_share_is_refused() {
    let f = Fixture::new();
    let installed = f.dir.path().join("installed");
    f.plant(&installed);
    let link = f.dir.path().join("to-share");
    let target = format!(r"\\{}", admin_share_of(&installed));
    std::os::windows::fs::symlink_dir(target, &link).unwrap();
    assert!(link.join(RG).is_file(), "the link must lead to the share");
    f.assert_not_run(&f.repo, &[link.into()], Path::new("."));
}

#[cfg(windows)]
#[test]
fn network_spellings_of_a_directory_are_refused() {
    let f = Fixture::new();
    let installed = f.dir.path().join("installed");
    f.plant(&installed);
    // Outside the repository, so only the spelling can refuse it: the loopback admin share.
    let share = admin_share_of(&installed);
    for (spelling, why) in [
        (format!(r"\\?\unc\{share}"), "on a network share"),
        (
            format!(r"\\?\GLOBALROOT\Device\Mup\{share}"),
            "a device path",
        ),
        (
            format!("//?/UNC/{}", share.replace('\\', "/")),
            "on a network share",
        ),
    ] {
        assert!(Path::new(&spelling).join(RG).is_file(), "{spelling}");
        let path = [spelling.into()];
        f.assert_not_run(&f.repo, &path, Path::new("."));
        let output = f.search(&f.repo, &path, Path::new("."));
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains(why), "{why}: {stderr}");
    }
}

/// Searches `.` from `cwd` with `home` as the home folder and the repository's `tools` on PATH.
fn search_with_home(f: &Fixture, cwd: &Path, home: &Path) -> Output {
    let tg = Path::new(env!("CARGO_BIN_EXE_tg"));
    f.command(tg, cwd, &[f.repo.join("tools").into()])
        .env("HOME", home)
        .env("USERPROFILE", home)
        .args(["search", "--column", "needle", "."])
        .output()
        .unwrap()
}

#[test]
fn a_repository_that_is_the_home_directory_does_not_hide_installed_programs() {
    let f = Fixture::new();
    let sub = f.repo.join("src");
    fs::create_dir(&sub).unwrap();
    let link = f.dir.path().join("home-link");
    link_directory(&f.repo, &link);
    for home in [&f.repo, &link] {
        let output = search_with_home(&f, &sub, home);
        assert!(f.marker().exists(), "HOME={home:?}: {output:?}");
        fs::remove_file(f.marker()).unwrap();
    }
}

#[test]
fn a_home_folder_inside_the_repository_does_not_make_it_trusted() {
    let f = Fixture::new();
    let inner = f.repo.join(".home");
    fs::create_dir(&inner).unwrap();
    let link = f.dir.path().join("home-link");
    link_directory(&inner, &link);
    for home in [&inner, &link] {
        let output = search_with_home(&f, &f.repo, home);
        assert!(!f.marker().exists(), "HOME={home:?}: {output:?}");
    }
}

#[test]
fn explicit_and_bundled_rg_still_run() {
    let f = Fixture::new();
    let output = f
        .command(Path::new(env!("CARGO_BIN_EXE_tg")), &f.repo, &[])
        .env("TG_RG_PATH", f.repo.join("tools").join(RG))
        .args(["search", "--column", "needle", "."])
        .output()
        .unwrap();
    assert!(f.marker().exists(), "explicit TG_RG_PATH: {output:?}");

    fs::remove_file(f.marker()).unwrap();
    // A bare name is not a path: it must not pick up the file in the current directory.
    let output = f
        .command(Path::new(env!("CARGO_BIN_EXE_tg")), &f.repo, &[".".into()])
        .env("TG_RG_PATH", RG)
        .args(["search", "--column", "needle", "."])
        .output()
        .unwrap();
    assert!(!f.marker().exists(), "bare TG_RG_PATH: {output:?}");
    // The same bare name still works when PATH has it outside the repository.
    let installed = f.dir.path().join("installed");
    f.plant(&installed);
    let output = f
        .command(
            Path::new(env!("CARGO_BIN_EXE_tg")),
            &f.repo,
            &[installed.into()],
        )
        .env("TG_RG_PATH", "rg")
        .args(["search", "--column", "needle", "."])
        .output()
        .unwrap();
    assert!(f.marker().exists(), "bare TG_RG_PATH from PATH: {output:?}");
    fs::remove_file(f.marker()).unwrap();
    let install = f.dir.path().join("install");
    f.plant(&install);
    let tg = install.join(if cfg!(windows) { "tg.exe" } else { "tg" });
    place(Path::new(env!("CARGO_BIN_EXE_tg")), &tg);
    let clean = f.dir.path().join("clean");
    fs::create_dir(&clean).unwrap();
    let output = f
        .command(&tg, &clean, &[])
        .args(["search", "--column", "needle"])
        .arg(&f.repo)
        .output()
        .unwrap();
    assert!(f.marker().exists(), "bundled rg: {output:?}");
}

#[test]
fn tg_search_fast_uses_the_same_lookup() {
    let f = Fixture::new();
    let fast = Path::new(env!("CARGO_BIN_EXE_tg-search-fast"));
    let output = f
        .command(fast, &f.repo, &[".".into(), f.repo.join("tools").into()])
        .args(["needle", "."])
        .output()
        .unwrap();
    assert!(!f.marker().exists(), "{output:?}");
}

/// The pattern is text: it is not looked at on disk, so it cannot make a directory "searched".
/// (On Windows a pattern shaped like a share path would otherwise be a request to that host.)
#[test]
fn a_pattern_that_names_a_directory_is_not_treated_as_a_searched_path() {
    let f = Fixture::new();
    let installed = f.dir.path().join("installed");
    f.plant(&installed);
    let output = f
        .command(
            Path::new(env!("CARGO_BIN_EXE_tg")),
            &f.repo,
            &[installed.clone().into()],
        )
        .args(["search", "--column", "-F"])
        .arg(&installed)
        .arg(".")
        .output()
        .unwrap();
    assert!(f.marker().exists(), "{output:?}");
}

#[test]
fn a_search_for_a_missing_path_behind_a_link_still_distrusts_the_repository() {
    let f = Fixture::new();
    let link = f.dir.path().join("link");
    // Into a subfolder: a link to the root would show `.git` without being resolved.
    fs::create_dir(f.repo.join("sub")).unwrap();
    link_directory(&f.repo.join("sub"), &link);
    let elsewhere = f.dir.path().join("elsewhere");
    fs::create_dir(&elsewhere).unwrap();
    f.assert_not_run(
        &elsewhere,
        &[f.repo.join("tools").into()],
        &link.join("missing"),
    );
}

/// `tg` in a project's own environment must not take an `rg` from the project above it.
#[test]
fn an_rg_in_a_folder_above_tg_is_never_run() {
    let f = Fixture::new();
    f.plant(&f.repo.join("benchmarks"));
    let scripts = f.repo.join(".venv").join("Scripts");
    fs::create_dir_all(&scripts).unwrap();
    let tg = scripts.join(if cfg!(windows) { "tg.exe" } else { "tg" });
    place(Path::new(env!("CARGO_BIN_EXE_tg")), &tg);
    let empty = f.dir.path().join("empty");
    fs::create_dir(&empty).unwrap();
    let search = || {
        f.command(&tg, &f.repo, &[empty.clone().into()])
            .args(["search", "--column", "needle", "."])
            .output()
            .unwrap()
    };
    let output = search();
    assert!(!f.marker().exists(), "{output:?}");

    // Positive control: one beside `tg` is still used.
    f.plant(&scripts);
    let output = search();
    assert!(f.marker().exists(), "{output:?}");
}

/// A command that is not a search does not look for `rg`, so it has nothing to warn about.
#[test]
fn another_command_does_not_warn_about_rg() {
    let f = Fixture::new();
    let output = f
        .command(
            Path::new(env!("CARGO_BIN_EXE_tg")),
            &f.repo,
            &[f.repo.join("tools").into()],
        )
        .env("TG_RUST_EARLY_RG", "1")
        .env("TG_RUST_EARLY_POSITIONAL_RG", "1")
        .args(["run", "--lang", "python", "foo($A)", "."])
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!stderr.contains("ignored rg"), "{stderr}");
}

/// What a Microsoft Store alias looks like on disk: an empty file with a reparse point that
/// cannot be followed. Starting this one fails, because it names no installed package.
#[cfg(windows)]
fn make_app_alias(path: &Path) {
    use std::ffi::c_void;
    use std::os::windows::fs::OpenOptionsExt;
    use std::os::windows::io::AsRawHandle;

    #[link(name = "kernel32")]
    extern "system" {
        fn DeviceIoControl(
            device: *mut c_void,
            code: u32,
            input: *const u8,
            input_len: u32,
            output: *mut c_void,
            output_len: u32,
            returned: *mut u32,
            overlapped: *mut c_void,
        ) -> i32;
    }
    const FSCTL_SET_REPARSE_POINT: u32 = 0x0009_00A4;
    const IO_REPARSE_TAG_APPEXECLINK: u32 = 0x8000_001B;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;

    let mut data = 3u32.to_le_bytes().to_vec();
    data.extend("x\0y\0z\0".encode_utf16().flat_map(u16::to_le_bytes));
    let mut buffer = IO_REPARSE_TAG_APPEXECLINK.to_le_bytes().to_vec();
    buffer.extend(u16::try_from(data.len()).unwrap().to_le_bytes());
    buffer.extend([0, 0]);
    buffer.extend(data);

    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .unwrap();
    let mut returned = 0;
    // SAFETY: the handle and the input buffer live across the call; there is no output buffer.
    let set = unsafe {
        DeviceIoControl(
            file.as_raw_handle().cast(),
            FSCTL_SET_REPARSE_POINT,
            buffer.as_ptr(),
            u32::try_from(buffer.len()).unwrap(),
            std::ptr::null_mut(),
            0,
            &mut returned,
            std::ptr::null_mut(),
        )
    };
    assert_ne!(set, 0, "{}", std::io::Error::last_os_error());
}

/// `tg` must try to start an alias installed outside the repository, and refuse one inside it.
#[cfg(windows)]
#[test]
fn an_app_alias_is_found_and_is_refused_inside_the_repository() {
    let f = Fixture::new();
    let type_list = |directory: &Path| {
        let output = f
            .command(
                Path::new(env!("CARGO_BIN_EXE_tg")),
                &f.repo,
                &[directory.into()],
            )
            .args(["search", "--type-list"])
            .output()
            .unwrap();
        String::from_utf8_lossy(&output.stderr).into_owned()
    };
    let installed = f.dir.path().join("aliases");
    make_app_alias(&installed.join(RG));
    assert!(
        fs::canonicalize(installed.join(RG)).is_err(),
        "the alias resolved"
    );
    let seen = type_list(&installed);
    assert!(seen.contains("failed to execute ripgrep"), "{seen}");

    let inside = f.repo.join("aliases");
    make_app_alias(&inside.join(RG));
    let seen = type_list(&inside);
    assert!(seen.contains("inside the repository"), "{seen}");
}
