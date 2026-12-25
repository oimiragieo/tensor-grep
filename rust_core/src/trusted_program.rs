//! Find a program on `PATH` that the repository being worked on cannot have supplied.

use std::env;
use std::path::{Path, PathBuf};

/// The first of `names` in the scripts folder of the activated environment (`VIRTUAL_ENV`).
/// Activating an environment means trusting its programs, wherever it lies.
pub fn activated_program<S: AsRef<Path>>(names: &[S]) -> Option<PathBuf> {
    let venv = PathBuf::from(env::var_os("VIRTUAL_ENV")?);
    let scripts = venv
        .is_absolute()
        .then(|| venv.join(if cfg!(windows) { "Scripts" } else { "bin" }))?;
    names
        .iter()
        .map(|name| scripts.join(name))
        .find(|path| is_executable(path))
}

/// The first of `names` in an absolute `PATH` entry that the repository cannot have supplied,
/// as a full path. `Err` says why a program was passed over, if one was. Refused: anything
/// inside a target (default: the current directory) or its working tree, inside the current
/// directory's working tree when that holds a target, or in the current directory itself.
/// Keep in step with `apply_policy.py::resolve_git`.
pub fn resolve_program(names: &[&str], targets: &[&Path]) -> Result<PathBuf, Option<String>> {
    let cwd = env::current_dir().ok();
    let home = env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" })
        .map(PathBuf::from)
        .filter(|home| home.is_absolute())
        .and_then(|home| canonical(&home))
        .map(key);
    let os_root = os_root();
    let targets: Vec<PathBuf> = if targets.is_empty() {
        cwd.iter().flat_map(|c| spellings(c)).collect()
    } else {
        targets.iter().flat_map(|t| spellings(t)).collect()
    };
    let mut untrusted = Vec::new();
    for mut directory in targets.iter().cloned() {
        if directory.is_file() {
            directory.pop();
        }
        if let Some(tree) = worktree_root(&directory) {
            untrusted.extend(spellings(tree));
        }
        untrusted.push(directory);
    }
    for spelling in cwd.iter().flat_map(|c| spellings(c)) {
        // An unrelated repository the caller happens to stand in is not distrusted.
        if let Some(tree) = worktree_root(&spelling) {
            if targets.iter().any(|t| contains(tree, t, &os_root)) {
                untrusted.extend(spellings(tree));
            }
        }
    }
    // The home folder holds the user's own tools. Only that very tree is exempt: a repository
    // that merely contains it stays distrusted.
    untrusted.retain(|directory| home.is_none() || canonical(directory).map(key) != home);
    let here = cwd.as_deref().and_then(canonical).map(key);

    let mut ignored = None;
    for entry in env::split_paths(&env::var_os("PATH").unwrap_or_default()) {
        // A relative or empty entry is never used; it is looked at only to report it.
        let relative = !entry.is_absolute();
        for name in names {
            let Ok(candidate) = std::path::absolute(entry.join(name)) else {
                continue;
            };
            if !is_executable(&candidate) {
                continue;
            }
            let parent = candidate.parent().and_then(canonical);
            // A share or device path is refused even when no directory is distrusted.
            let mut reason = if cfg!(windows) {
                unconfinable(&candidate).or_else(|| leaves_local_drive_for_share(&candidate))
            } else {
                None
            };
            let inside = |root: &PathBuf| {
                // As written and with the directory's links followed: either can refuse.
                // A directory that cannot be resolved cannot be shown to be outside.
                contains(root, &candidate, &os_root)
                    || parent
                        .as_ref()
                        .is_none_or(|p| contains(root, &p.join(name), &os_root))
            };
            if reason.is_none() && untrusted.iter().any(inside) {
                reason = Some("inside the repository");
            }
            if let Some(reason) = reason {
                let program = name.strip_suffix(".exe").unwrap_or(name);
                ignored.get_or_insert_with(|| {
                    format!("ignored {program} at {}: {reason}", candidate.display())
                });
            } else if !relative && parent.map(key) != here {
                return Ok(candidate);
            }
        }
    }
    Err(ignored)
}

/// The program of a `--lint-cmd` or `--test-cmd` the user typed. A path runs as typed. A bare
/// name comes from the activated environment (`VIRTUAL_ENV`), or else from a `PATH` entry the
/// repository cannot have supplied. Commands from policy files or MCP never reach native `tg`.
pub fn resolve_validation_program(program: &str, working_dir: &Path) -> Result<PathBuf, String> {
    if Path::new(program).parent() != Some(Path::new("")) {
        return Ok(program.into());
    }
    let mut names = vec![program.to_string()];
    if cfg!(windows) {
        let with_exe = format!("{program}.exe");
        if program.contains('.') {
            names.push(with_exe);
        } else {
            names = vec![with_exe];
        }
    }
    if let Some(found) = activated_program(&names) {
        return Ok(found);
    }
    let names: Vec<&str> = names.iter().map(String::as_str).collect();
    resolve_program(&names, &[working_dir]).map_err(|notice| {
        notice.unwrap_or_else(|| format!("validation command `{program}` was not found on PATH"))
    })
}

/// Why a path that `tg` inserts must not reach `program`, as Python's policy commands decide it:
/// on Windows a batch file, or `cmd.exe`, reads its arguments again as command text. A batch file
/// gets them escaped, so there only the part below `working_dir` is held to the rule.
pub fn batch_argument_refusal(
    program: &Path,
    inserted: &str,
    working_dir: &Path,
) -> Option<String> {
    if !cfg!(windows) {
        return None;
    }
    // The name as given and the one it leads to: either may be what makes it a batch file.
    let names: Vec<String> = [Some(program.to_path_buf()), program.canonicalize().ok()]
        .iter()
        .flatten()
        .filter_map(|path| path.file_name())
        .map(|name| name.to_string_lossy().to_lowercase())
        .map(|name| name.trim_end_matches(['.', ' ']).to_string())
        .collect();
    let cmd_exe = names.iter().any(|name| name == "cmd" || name == "cmd.exe");
    let batch = |name: &String| name.ends_with(".cmd") || name.ends_with(".bat");
    if !cmd_exe && !names.iter().any(batch) {
        return None;
    }
    let root = std::path::absolute(working_dir).ok().filter(|_| !cmd_exe);
    let below = root.and_then(|root| Path::new(inserted).strip_prefix(&root).ok()?.to_str());
    let special = ['&', '|', '<', '>', '^', '%', '!', '"', '\r', '\n'];
    below.unwrap_or(inserted).contains(special).then(|| {
        format!(
            "{} runs through cmd.exe, which would read part of the edited file name '{inserted}' \
             as a command; rename it or use a program that is not a batch file",
            program.display()
        )
    })
}

fn is_executable(path: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(path).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
    }
    #[cfg(not(unix))]
    path.is_file()
}

/// Whether `path` is `root` or beneath it. The root of the OS filesystem holds everything on
/// PATH, so nothing beneath it counts.
fn contains(root: &Path, path: &Path, os_root: &str) -> bool {
    let (root, path) = (PathBuf::from(key(root)), PathBuf::from(key(path)));
    path == root || (root != Path::new(os_root) && path.starts_with(&root))
}

/// A resolved path on a network share. `\\?\Volume{...}`, a volume mounted in a folder, is not.
fn is_share(path: &Path) -> bool {
    let text = path.to_string_lossy().replace('/', r"\").to_lowercase();
    text.starts_with(r"\\?\unc\")
        || text.starts_with(r"\\?\globalroot\")
        || (text.starts_with(r"\\") && !text.starts_with(r"\\?\"))
}

/// A link on a local drive that leads to a share. A mapped drive, whose root is itself a share,
/// is the user's own set-up: a repository cannot create one.
fn leaves_local_drive_for_share(path: &Path) -> Option<&'static str> {
    let why = |p: &Path| p.canonicalize().ok().and_then(|r| share_reason(&r));
    // A Store alias cannot be resolved; the folder that holds it still says where it is.
    let reason = match path.canonicalize() {
        Ok(resolved) => share_reason(&resolved),
        Err(_) => why(path.parent()?),
    }?;
    let mapped = path.ancestors().last().and_then(why).is_some();
    (!mapped).then_some(reason)
}

/// Why a resolved path is off this computer: a device path is named as one.
fn share_reason(resolved: &Path) -> Option<&'static str> {
    is_share(resolved).then(|| unconfinable(resolved).unwrap_or("on a network share"))
}

/// Why a Windows path as given cannot be confined to a local directory, in Python's words.
pub(crate) fn unconfinable(path: &Path) -> Option<&'static str> {
    let given = plain(path).to_string_lossy().replace('/', r"\");
    if given.starts_with(r"\\?\") || given.starts_with(r"\\.\") {
        Some("a device path")
    } else {
        given.starts_with(r"\\").then_some("on a network share")
    }
}

/// `/`, or the drive that holds Windows, in comparison form.
#[cfg(not(windows))]
fn os_root() -> String {
    "/".to_string()
}

#[cfg(windows)]
fn os_root() -> String {
    let mut buffer = [0u16; 260];
    // SAFETY: the buffer is writable for the length passed.
    let length = unsafe {
        windows_sys::Win32::System::SystemInformation::GetSystemDirectoryW(
            buffer.as_mut_ptr(),
            buffer.len() as u32,
        )
    } as usize;
    // A failed call leaves this empty, which exempts no drive.
    let directory = String::from_utf16_lossy(&buffer[..length.min(buffer.len())]);
    directory.chars().take(3).collect::<String>().to_lowercase()
}

/// `path` without a `\\?\` prefix, such as `canonicalize` adds on Windows, where what follows is
/// an ordinary `UNC\` or drive path. Any other form keeps its prefix.
fn plain(path: &Path) -> PathBuf {
    let spelled = path.to_string_lossy().replace('/', r"\");
    let Some(rest) = spelled.strip_prefix(r"\\?\") else {
        return path.to_path_buf();
    };
    if rest
        .get(..4)
        .is_some_and(|p| p.eq_ignore_ascii_case(r"UNC\"))
    {
        PathBuf::from(format!(r"\\{}", &rest[4..]))
    } else if matches!(rest.as_bytes(), [drive, b':'] | [drive, b':', b'\\', ..] if drive.is_ascii_alphabetic())
    {
        PathBuf::from(rest)
    } else {
        PathBuf::from(spelled)
    }
}

fn canonical(path: &Path) -> Option<PathBuf> {
    path.canonicalize().ok().map(|p| plain(&p))
}

/// `path` made absolute as written, and with links followed.
fn spellings(path: &Path) -> Vec<PathBuf> {
    let written = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let mut all = vec![plain(&written)];
    // A target that does not exist yet still resolves through its nearest existing parent.
    all.extend(written.ancestors().find_map(|parent| {
        let resolved = canonical(parent)?;
        let rest = written.strip_prefix(parent).ok()?;
        Some(if rest.as_os_str().is_empty() {
            resolved
        } else {
            resolved.join(rest)
        })
    }));
    all
}

/// Comparison form: Windows and macOS filesystems ignore case by default.
fn key(path: impl AsRef<Path>) -> String {
    let text = plain(path.as_ref()).to_string_lossy().into_owned();
    if cfg!(windows) {
        text.replace('/', r"\").to_lowercase()
    } else if cfg!(target_os = "macos") {
        text.to_lowercase()
    } else {
        text
    }
}

fn worktree_root(start: &Path) -> Option<&Path> {
    start
        .ancestors()
        .find(|dir| dir.join(".git").exists() || dir.join(".jj").exists())
}

#[cfg(test)]
mod tests {
    use super::*;

    // A repository at a drive or filesystem root cannot be set up on a test machine.
    #[test]
    fn only_the_os_root_is_too_wide_to_be_a_repository() {
        let base = if cfg!(windows) { r"C:\" } else { "/" };
        let at = |rest: &str| Path::new(base).join(rest);
        let os = key(base);
        assert!(!contains(Path::new(base), &at("users/me/rg"), &os));
        assert!(contains(&at("work/repo"), &at("work/repo/bin/rg"), &os));
        assert!(!contains(&at("work/repo"), &at("work/repo2/rg"), &os));
        // A repository at the root of another drive is still a repository.
        if cfg!(windows) {
            let drive = Path::new(r"Q:\");
            assert!(contains(drive, &drive.join("bin/rg"), &os));
        }
    }

    #[test]
    fn unconfinable_paths_say_why() {
        for local in [r"C:\t\rg.exe", r"\\?\C:\t\rg.exe", "//?/c:/t/rg.exe"] {
            assert_eq!(unconfinable(Path::new(local)), None, "{local}");
        }
        for share in [
            r"\\host\share\rg.exe",
            r"\\?\UNC\host\share\rg.exe",
            r"\\?\unc\host\share\rg.exe",
            "//?/Unc/host/share/rg.exe",
        ] {
            let why = unconfinable(Path::new(share));
            assert_eq!(why, Some("on a network share"), "{share}");
        }
        for device in [
            r"\\?\GLOBALROOT\Device\Mup\host\share\rg.exe",
            r"\\.\C:\t\rg.exe",
            r"\\?\Volume{0}\rg.exe",
        ] {
            let why = unconfinable(Path::new(device));
            assert_eq!(why, Some("a device path"), "{device}");
        }
    }

    #[test]
    fn the_extended_prefix_is_stripped_only_where_the_rest_is_ordinary() {
        let share = key(r"\\host\share\repo");
        for spelling in [r"\\?\UNC\host\share\repo", r"\\?\unc\host\share\repo"] {
            assert_eq!(key(spelling), share, "{spelling}");
        }
        assert_eq!(key(r"\\?\C:\repo"), key(r"C:\repo"));
        let volume = Path::new(r"\\?\Volume{0}\repo");
        assert_eq!(plain(volume), volume);
    }

    #[test]
    fn a_resolved_device_path_is_named_as_one() {
        let why = |path: &str| share_reason(Path::new(path));
        let device = r"\\?\GLOBALROOT\Device\Mup\host\share\rg.exe";
        assert_eq!(why(device), Some("a device path"));
        let share = r"\\?\UNC\host\share\rg.exe";
        assert_eq!(why(share), Some("on a network share"));
        assert_eq!(why(r"\\?\C:\t\rg.exe"), None);
    }

    #[test]
    fn a_resolved_volume_is_local_and_a_resolved_share_is_not() {
        for local in [r"\\?\C:\t\rg.exe", r"\\?\Volume{0}\t\rg.exe", "/usr/bin/rg"] {
            assert!(!is_share(Path::new(local)), "{local}");
        }
        for share in [
            r"\\?\UNC\host\share\rg.exe",
            r"\\host\share\rg.exe",
            r"\\?\GLOBALROOT\Device\Mup\host\share\rg.exe",
        ] {
            assert!(is_share(Path::new(share)), "{share}");
        }
    }
}
