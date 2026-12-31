//! Hardened `git` for the native checkpoint path.

use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Once;
#[cfg(windows)]
use tensor_grep_rs::python_sidecar::execute_sidecar_command;
use tensor_grep_rs::trusted_program::resolve_program;

const GIT: &[&str] = &[if cfg!(windows) { "git.exe" } else { "git" }];

/// Asks Python whether the project's git metadata lets git start, so checkpoints follow the same
/// rule as the other commands (`git_project_config.py`). No clear yes means no.
#[cfg(windows)]
pub(crate) fn check_git_project(root: &Path) -> anyhow::Result<()> {
    // git is given the folder as text; a lossy copy would name a folder that was not checked.
    let Some(name) = root.to_str() else {
        anyhow::bail!("cannot create a checkpoint: {root:?} is not valid Unicode");
    };
    // Without repository metadata there is nothing to check, and without git nothing to start.
    if !root
        .ancestors()
        .any(|folder| may_exist(&folder.join(".git")) || may_exist(&folder.join("HEAD")))
        || resolve_program(GIT, &[root]).is_err()
    {
        return Ok(());
    }
    let name = tensor_grep_rs::clean_windows_extended_path(Path::new(name));
    let failure = match execute_sidecar_command("git_check", vec![name], None) {
        Ok(answer) if answer.exit_code == 0 => return Ok(()),
        // Exit 1 is the check's own refusal; anything else means it did not run.
        Ok(answer) if answer.exit_code == 1 => match answer.stderr.trim() {
            "" => "git was not started: the settings check gave no reason".to_string(),
            reason => reason.to_string(),
        },
        Ok(answer) => could_not_check(&answer.stderr),
        Err(error) => could_not_check(&format!("{} {}", error.message, error.stderr)),
    };
    anyhow::bail!("cannot create a checkpoint: {failure}")
}

#[cfg(windows)]
fn could_not_check(detail: &str) -> String {
    format!(
        "git was not started: its settings check could not run; install or update the \
         tensor-grep Python package, or run without --checkpoint. Detail: {}",
        detail.trim()
    )
}

/// Only "not found" means absent; a path that cannot be looked at is left to the check.
#[cfg(windows)]
fn may_exist(path: &Path) -> bool {
    use std::io::ErrorKind;
    path.symlink_metadata().map_or_else(
        |error| !matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory),
        |_| true,
    )
}

/// Git for checkpoint reads of an untrusted repository: its config must not get to run an
/// fsmonitor script. Mirrors `diff_impact_git.py::git_cmd` / `git_env`.
pub(crate) fn checkpoint_git(targets: &[&Path]) -> Command {
    let git = resolve_program(GIT, targets).unwrap_or_else(|notice| {
        if let Some(notice) = notice {
            static WARNED: Once = Once::new();
            WARNED.call_once(|| eprintln!("warning: {notice}"));
        }
        // Absolute and absent: the spawn fails exactly as when git is not installed.
        env::current_exe()
            .ok()
            .and_then(|exe| Some(exe.parent()?.join("_unresolved").join("git.exe")))
            .unwrap_or_else(|| PathBuf::from(r"C:\_unresolved\git.exe"))
    });
    let mut command = Command::new(git);
    command.args(["-c", "core.quotepath=false", "-c", "core.fsmonitor=false"]);
    for name in [
        "GIT_DIFF_OPTS",
        "GIT_EXTERNAL_DIFF",
        "GIT_PAGER",
        "PAGER",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_DIFF_PATH_COUNTER",
        "GIT_DIFF_PATH_TOTAL",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
    ] {
        command.env_remove(name);
    }
    // No hooks, and no transport: a partial clone must not fetch while tg reads it.
    command.args([
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "safe.bareRepository=explicit",
    ]);
    command
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("LC_ALL", "C")
        .env("GIT_ALLOW_PROTOCOL", "none")
        .env("GIT_NO_LAZY_FETCH", "1");
    command
}
