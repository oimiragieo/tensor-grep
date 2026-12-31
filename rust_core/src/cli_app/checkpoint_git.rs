//! Hardened `git` for the native checkpoint path.

use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Once;
use tensor_grep_rs::trusted_program::resolve_program;

/// Git for checkpoint reads of an untrusted repository: its config must not get to run an
/// fsmonitor script. Mirrors `diff_impact_git.py::git_cmd` / `git_env`.
pub(crate) fn checkpoint_git(targets: &[&Path]) -> Command {
    let git = resolve_program(&[if cfg!(windows) { "git.exe" } else { "git" }], targets)
        .unwrap_or_else(|notice| {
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
