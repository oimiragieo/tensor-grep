//! Hardened `git` for the native checkpoint path.

use std::process::Command;

/// Git for checkpoint reads of an untrusted repository: its config must not get to run an
/// fsmonitor script. Mirrors `diff_impact_git.py::git_cmd` / `git_env`.
pub(crate) fn checkpoint_git() -> Command {
    let mut command = Command::new("git");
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
    command.env("GIT_TERMINAL_PROMPT", "0").env("LC_ALL", "C");
    command
}
