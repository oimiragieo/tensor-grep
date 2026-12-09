//! Keep selected runtime owners alive until a delegated Windows process settles.
#![cfg(windows)]

use crate::frontdoor_hops::TG_FRONTDOOR_HOPS_ENV;
use crate::managed_runtime_python::configure_managed_runtime_command;
use crate::managed_runtime_resolver::ManagedRuntime;
use std::ffi::OsString;
use std::io;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::process::{Child, Command, Stdio};
use std::time::Duration;
use windows_sys::Win32::Foundation::{
    DuplicateHandle, DUPLICATE_SAME_ACCESS, WAIT_FAILED, WAIT_OBJECT_0, WAIT_TIMEOUT,
};
use windows_sys::Win32::System::Threading::{
    GetCurrentProcess, TerminateProcess, WaitForSingleObject,
};

#[derive(Debug)]
pub struct UnsettledChild {
    pub error: io::Error,
    pub runtime: ManagedRuntime,
    pub child: Child,
    pub process_handle: Option<OwnedHandle>,
}

/// Fail closed when process termination cannot be confirmed.
pub(crate) fn fail_stop_unsettled(unsettled: UnsettledChild) -> ! {
    let UnsettledChild {
        runtime,
        child,
        process_handle,
        error,
    } = unsettled;
    std::mem::forget((runtime, child, process_handle));
    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        use std::io::Write;
        let _ = writeln!(
            std::io::stderr().lock(),
            "fatal: termination requested; child settlement unproven: {error}"
        );
    }));
    std::process::exit(2)
}

pub(crate) enum LaunchFailure {
    Io(io::Error),
    Unsettled(Box<UnsettledChild>),
}

fn handoff_job_breakaway_policy(args: &[OsString]) -> crate::win_job::JobBreakawayPolicy {
    let first = args.first().and_then(|arg| arg.to_str());
    if matches!(first, Some("upgrade" | "update")) {
        return crate::win_job::JobBreakawayPolicy::AllowBreakaway;
    }
    if first == Some("session") {
        let mut non_flag_subargs = args[1..]
            .iter()
            .filter_map(|arg| arg.to_str())
            .take_while(|arg| *arg != "--")
            .filter(|arg| !arg.starts_with('-'));
        if non_flag_subargs.next() == Some("daemon") && non_flag_subargs.next() == Some("start") {
            return crate::win_job::JobBreakawayPolicy::AllowBreakaway;
        }
    }
    crate::win_job::JobBreakawayPolicy::DenyBreakaway
}

pub(crate) fn launch_selected_native(
    runtime: ManagedRuntime,
    args: &[OsString],
    hops: u32,
) -> Result<i32, LaunchFailure> {
    let mut command = Command::new(&runtime.native);
    command
        .args(args)
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .env(TG_FRONTDOOR_HOPS_ENV, hops.to_string());
    configure_managed_runtime_command(&mut command, &runtime.python, &runtime.native);
    let breakaway_policy = handoff_job_breakaway_policy(args);
    let (_job_handle, mut child) =
        crate::win_job::spawn_in_kill_on_close_job(&mut command, breakaway_policy)
            .map_err(LaunchFailure::Io)?;
    let status = match child.wait() {
        Ok(status) => status,
        Err(wait_error) => {
            let process_handle = duplicate_process_handle(&child).ok();
            let recovery = recover_wait_failure(wait_error, || match process_handle.as_ref() {
                Some(handle) => terminate_and_confirm(handle, Duration::from_secs(10)),
                None => {
                    let _ = child.kill();
                    Err(io::Error::other("could not duplicate child process handle"))
                }
            });
            match recovery {
                WaitRecoveryError::Settled(error) => return Err(LaunchFailure::Io(error)),
                WaitRecoveryError::Unconfirmed(error) => {
                    return Err(LaunchFailure::Unsettled(Box::new(UnsettledChild {
                        error,
                        runtime,
                        child,
                        process_handle,
                    })))
                }
            }
        }
    };
    Ok(status.code().unwrap_or(1))
}

fn duplicate_process_handle(child: &Child) -> io::Result<OwnedHandle> {
    let mut duplicate = std::ptr::null_mut();
    let current = unsafe { GetCurrentProcess() };
    if unsafe {
        DuplicateHandle(
            current,
            child.as_raw_handle(),
            current,
            &mut duplicate,
            0,
            0,
            DUPLICATE_SAME_ACCESS,
        )
    } == 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { OwnedHandle::from_raw_handle(duplicate) })
}

fn terminate_and_confirm(handle: &OwnedHandle, timeout: Duration) -> io::Result<bool> {
    let raw = handle.as_raw_handle();
    let _ = unsafe { TerminateProcess(raw, 2) };
    let timeout_ms = timeout.as_millis().min(u32::MAX as u128) as u32;
    match unsafe { WaitForSingleObject(raw, timeout_ms) } {
        WAIT_OBJECT_0 => Ok(true),
        WAIT_TIMEOUT => Ok(false),
        WAIT_FAILED => Err(io::Error::last_os_error()),
        _ => Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "unexpected process wait result",
        )),
    }
}

fn wait_failure_error(wait_error: io::Error) -> io::Error {
    io::Error::other(format!(
        "managed child wait failed after termination was confirmed: {wait_error}"
    ))
}

enum WaitRecoveryError {
    Settled(io::Error),
    Unconfirmed(io::Error),
}

fn recover_wait_failure(
    wait_error: io::Error,
    confirm: impl FnOnce() -> io::Result<bool>,
) -> WaitRecoveryError {
    match confirm() {
        Ok(true) => WaitRecoveryError::Settled(wait_failure_error(wait_error)),
        Ok(false) => WaitRecoveryError::Unconfirmed(wait_error),
        Err(confirm_error) => WaitRecoveryError::Unconfirmed(io::Error::other(format!(
            "{wait_error}; termination confirmation failed: {confirm_error}"
        ))),
    }
}

#[cfg(test)]
mod tests {
    use super::{
        duplicate_process_handle, handoff_job_breakaway_policy, recover_wait_failure,
        terminate_and_confirm, wait_failure_error, WaitRecoveryError,
    };
    use crate::win_job::JobBreakawayPolicy;
    use std::ffi::OsString;
    use std::io;
    use std::process::Command;
    use std::time::Duration;

    #[test]
    fn handoff_job_breakaway_allows_upgrade_update_and_daemon_start() {
        let to_args = |items: &[&str]| items.iter().map(OsString::from).collect::<Vec<_>>();
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["update"])),
            JobBreakawayPolicy::AllowBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["upgrade"])),
            JobBreakawayPolicy::AllowBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["session", "daemon", "start"])),
            JobBreakawayPolicy::AllowBreakaway
        );
        // Option-first searches and `--` operands must never receive breakaway.
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["-e", "update"])),
            JobBreakawayPolicy::DenyBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["--regexp", "upgrade"])),
            JobBreakawayPolicy::DenyBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["--verbose", "update"])),
            JobBreakawayPolicy::DenyBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["--", "update"])),
            JobBreakawayPolicy::DenyBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["session", "--", "daemon", "start"])),
            JobBreakawayPolicy::DenyBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["session", "daemon", "stop"])),
            JobBreakawayPolicy::DenyBreakaway
        );
        assert_eq!(
            handoff_job_breakaway_policy(&to_args(&["doctor"])),
            JobBreakawayPolicy::DenyBreakaway
        );
    }

    #[test]
    fn update_handoff_policy_wires_breakaway_env_into_windows_job_spawn() {
        use std::io::Read;
        use std::process::Stdio;

        let run_with_policy = |args: &[&str]| -> String {
            let os_args = args.iter().map(OsString::from).collect::<Vec<_>>();
            let policy = handoff_job_breakaway_policy(&os_args);
            let mut cmd = Command::new("powershell.exe");
            cmd.args([
                "-NoProfile",
                "-Command",
                "Write-Output $env:TG_WIN_JOB_NO_BREAKAWAY",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
            let (job, mut child) =
                crate::win_job::spawn_in_kill_on_close_job(&mut cmd, policy).unwrap();
            let mut stdout = String::new();
            child
                .stdout
                .take()
                .unwrap()
                .read_to_string(&mut stdout)
                .unwrap();
            assert!(child.wait().unwrap().success());
            drop(job);
            stdout.trim().to_string()
        };

        assert_eq!(run_with_policy(&["update"]), "");
        assert_eq!(run_with_policy(&["-e", "update"]), "1");
    }

    #[test]
    fn wait_failure_settlement_is_a_nonzero_error_preserving_original() {
        let mut child = Command::new("powershell.exe")
            .args(["-NoProfile", "-Command", "Start-Sleep -Seconds 30"])
            .spawn()
            .unwrap();
        let handle = duplicate_process_handle(&child).unwrap();

        let result =
            recover_wait_failure(io::Error::other("injected primary wait failure"), || {
                terminate_and_confirm(&handle, Duration::from_secs(10))
            });

        match result {
            WaitRecoveryError::Settled(error) => {
                assert_eq!(error.kind(), io::ErrorKind::Other);
                assert!(error.to_string().contains("injected primary wait failure"));
            }
            WaitRecoveryError::Unconfirmed(error) => panic!("child settlement failed: {error}"),
        }
        assert!(child.wait().is_ok());
    }

    #[test]
    fn unconfirmed_wait_failure_retains_original_diagnostic() {
        let result =
            recover_wait_failure(io::Error::other("injected primary wait failure"), || {
                Ok(false)
            });

        match result {
            WaitRecoveryError::Unconfirmed(error) => {
                assert_eq!(error.to_string(), "injected primary wait failure");
            }
            WaitRecoveryError::Settled(error) => panic!("unexpected settlement: {error}"),
        }
        assert!(wait_failure_error(io::Error::other("injected"))
            .to_string()
            .contains("injected"));
    }
}
