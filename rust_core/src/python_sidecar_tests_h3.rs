use super::{
    command_for_executable, is_long_running_passthrough_command, passthrough_job_breakaway_policy,
};
use crate::win_job::JobBreakawayPolicy;
use std::ffi::OsStr;

#[test]
fn command_for_executable_never_wraps_batch_shim_in_cmd() {
    // H3 audit: a resolved .bat/.cmd Python interpreter must be launched via Command::new
    // so std applies the CVE-fixed per-arg escaping -- never `cmd /d /c <path>`, which would
    // let a caller-supplied &/|/% re-parse as an injected command (BatBadBut CVE-2024-24576).
    let shim: &OsStr = if cfg!(windows) {
        OsStr::new("C:\\py\\python.bat")
    } else {
        OsStr::new("python.bat")
    };
    let command = command_for_executable(shim);
    let program = command.get_program().to_string_lossy().to_lowercase();
    assert!(
        program.ends_with("python.bat"),
        "expected the shim as the program, got {program}"
    );
    assert_ne!(program, "cmd", "must not wrap the shim in cmd.exe");
}

#[test]
fn command_for_executable_plain_program_untouched() {
    let program = OsStr::new("python");
    assert_eq!(command_for_executable(program).get_program(), program);
}

#[test]
fn lsp_status_is_not_exempt() {
    let args = vec!["status".to_string(), "--json".to_string()];
    assert!(!is_long_running_passthrough_command("lsp", &args));
}

#[test]
fn lsp_status_after_callback_options_is_not_exempt() {
    let with_provider = vec![
        "--provider".to_string(),
        "native".to_string(),
        "status".to_string(),
        "--json".to_string(),
    ];
    assert!(!is_long_running_passthrough_command("lsp", &with_provider));

    let with_equals_and_path = vec![
        "--provider=native".to_string(),
        "--path".to_string(),
        ".".to_string(),
        "status".to_string(),
    ];
    assert!(!is_long_running_passthrough_command(
        "lsp",
        &with_equals_and_path
    ));
}

#[test]
fn an_interactive_or_policy_run_is_not_time_limited() {
    let run = |args: &[&str]| {
        let args: Vec<String> = args.iter().map(|arg| arg.to_string()).collect();
        is_long_running_passthrough_command("run", &args)
    };
    assert!(run(&["--pattern", "foo($A)", "--interactive", "."]));
    assert!(run(&["--apply", "--policy", "policy.json", "."]));
    assert!(!run(&["--pattern", "foo($A)", "--selector", "call", "."]));
    assert!(!run(&[]));
}

#[test]
fn unrelated_one_shot_commands_are_not_exempt() {
    assert!(!is_long_running_passthrough_command("doctor", &[]));
    assert!(!is_long_running_passthrough_command(
        "map",
        &["--json".to_string()]
    ));
    assert!(!is_long_running_passthrough_command(
        "checkpoint",
        &["create".to_string()]
    ));
    assert!(!is_long_running_passthrough_command("upgrade", &[]));
}

#[test]
fn passthrough_job_breakaway_allows_upgrade_update_and_daemon_start() {
    assert_eq!(
        passthrough_job_breakaway_policy("upgrade", &[]),
        JobBreakawayPolicy::AllowBreakaway
    );
    assert_eq!(
        passthrough_job_breakaway_policy("update", &[]),
        JobBreakawayPolicy::AllowBreakaway
    );
    assert_eq!(
        passthrough_job_breakaway_policy("session", &["daemon".to_string(), "start".to_string()]),
        JobBreakawayPolicy::AllowBreakaway
    );
    assert_eq!(
        passthrough_job_breakaway_policy("session", &["daemon".to_string(), "stop".to_string()]),
        JobBreakawayPolicy::DenyBreakaway
    );
    assert_eq!(
        passthrough_job_breakaway_policy("doctor", &[]),
        JobBreakawayPolicy::DenyBreakaway
    );
}
