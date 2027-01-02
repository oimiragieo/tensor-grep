//! What `tg` does with a signal (a console event on Windows) while files may have to be put back.
//!
//! [`for_python`] waits for the Python child that does the work; [`hold`] covers the native
//! apply, check and rollback of `tg run`.

use std::sync::atomic::{AtomicBool, Ordering};

static SEEN: AtomicBool = AtomicBool::new(false);
static CUT: AtomicBool = AtomicBool::new(false);
static SAY: AtomicBool = AtomicBool::new(false);

// A native check rollback keeps the old content in memory, so there is no folder to name.
#[cfg(unix)]
const MESSAGE: &[u8] = b"tensor-grep: interrupted; putting files back, please wait. \
Ending the process now can leave a mixed state. Ctrl+\\ ends it now.\n";
#[cfg(windows)]
const MESSAGE: &[u8] = b"tensor-grep: interrupted; putting files back, please wait. \
Ending the process now can leave a mixed state.\n";

/// Whether a held signal or event has arrived.
pub fn interrupted() -> bool {
    SEEN.load(Ordering::SeqCst)
}

/// True once after a held signal: the running check is to be stopped now.
pub fn take_cut() -> bool {
    CUT.swap(false, Ordering::SeqCst)
}

/// Returns whether this is the first one.
fn note() -> bool {
    let first = !SEEN.swap(true, Ordering::SeqCst);
    if first {
        CUT.store(true, Ordering::SeqCst);
    }
    first && SAY.load(Ordering::SeqCst)
}

// Only async-signal-safe calls in here: atomics and write.
#[cfg(unix)]
extern "C" fn noted(signal: libc::c_int) {
    SIGNAL.store(signal, Ordering::SeqCst);
    if note() {
        unsafe { libc::write(2, MESSAGE.as_ptr().cast(), MESSAGE.len()) };
    }
}

#[cfg(unix)]
static SIGNAL: std::sync::atomic::AtomicI32 = std::sync::atomic::AtomicI32::new(0);

#[cfg(windows)]
unsafe extern "system" fn noted(event: u32) -> windows_sys::core::BOOL {
    use std::io::Write;
    if note() {
        let _ = std::io::stderr().write_all(MESSAGE);
    }
    // 0 and 1 are Ctrl+C and Ctrl+Break. Any other ends the process when this returns, so keep
    // waiting: Windows allows a few seconds.
    if event > 1 {
        std::thread::sleep(std::time::Duration::from_secs(30));
    }
    1
}

/// Signals are only noted while this lives. On Unix `tg` then ends with the one it got.
pub struct Hold {
    #[cfg(unix)]
    previous: Vec<(libc::c_int, libc::sigaction)>,
}

/// With `say`, the first signal also writes one line to stderr.
pub fn hold(say: bool) -> Hold {
    SEEN.store(false, Ordering::SeqCst);
    CUT.store(false, Ordering::SeqCst);
    SAY.store(say, Ordering::SeqCst);
    #[cfg(windows)]
    unsafe {
        windows_sys::Win32::System::Console::SetConsoleCtrlHandler(Some(noted), 1);
    }
    Hold {
        #[cfg(unix)]
        previous: [libc::SIGINT, libc::SIGTERM, libc::SIGHUP]
            .into_iter()
            .map(|signal| unsafe {
                let mut action: libc::sigaction = std::mem::zeroed();
                action.sa_sigaction = noted as *const () as libc::sighandler_t;
                action.sa_flags = libc::SA_RESTART;
                libc::sigemptyset(&mut action.sa_mask);
                let mut previous: libc::sigaction = std::mem::zeroed();
                libc::sigaction(signal, std::ptr::null(), &mut previous);
                // A signal that was ignored (nohup) stays ignored.
                if previous.sa_sigaction != libc::SIG_IGN {
                    libc::sigaction(signal, &action, std::ptr::null_mut());
                }
                (signal, previous)
            })
            .collect(),
    }
}

impl Drop for Hold {
    fn drop(&mut self) {
        #[cfg(windows)]
        unsafe {
            windows_sys::Win32::System::Console::SetConsoleCtrlHandler(Some(noted), 0);
        }
        #[cfg(unix)]
        {
            for (signal, previous) in &self.previous {
                unsafe { libc::sigaction(*signal, previous, std::ptr::null_mut()) };
            }
            if interrupted() {
                crate::unix_signal_forward::end_by(SIGNAL.load(Ordering::SeqCst));
            }
        }
    }
}

/// Waits with a Python child; see [`for_python`].
pub(crate) struct ChildGuard {
    #[cfg(unix)]
    forward: Option<crate::unix_signal_forward::SignalForward>,
    #[cfg(windows)]
    _console: Option<Hold>,
}

/// `shares_group` is the unbounded wait, whose child stays in `tg`'s process group.
pub(crate) fn for_python(pid: u32, command: &str, shares_group: bool) -> ChildGuard {
    // These write files and put them back when interrupted: wait for that, never cut it short.
    let writes = matches!(command, "run" | "checkpoint");
    #[cfg(unix)]
    {
        use crate::unix_signal_forward::SignalForward;
        let pid = pid as libc::pid_t;
        ChildGuard {
            forward: if shares_group {
                SignalForward::to_shared_group_child(pid, writes)
            } else {
                SignalForward::to_group(pid, !writes)
            },
        }
    }
    #[cfg(windows)]
    {
        // The console signals Python itself. Ending tg would end Python's job, mid-rollback.
        let _ = (pid, shares_group);
        ChildGuard {
            _console: writes.then(|| hold(false)),
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (pid, writes, shares_group);
        ChildGuard {}
    }
}

/// The error for a Python command that reached its time limit.
pub(crate) fn timed_out_message(
    command: &str,
    args: &[String],
    limit: std::time::Duration,
) -> String {
    let writes = match command {
        "checkpoint" => args.first().is_some_and(|arg| arg == "undo"),
        "run" => args.iter().any(|arg| arg == "--apply"),
        _ => false,
    };
    let left = if writes {
        "; files may still be changed. Copies saved by an undo are in \
         .tensor-grep/checkpoints/saved/"
    } else {
        ""
    };
    let ms = limit.as_millis();
    format!(
        "Python passthrough command `{command}` timed out after {ms} ms and was terminated{left}"
    )
}

impl ChildGuard {
    /// After a signal `finish` ends `tg`, so an error has to be said before it.
    pub(crate) fn report(&self, error: &str) {
        #[cfg(unix)]
        if self.forward.as_ref().is_some_and(|f| f.signalled()) {
            // Not eprintln: after a closed terminal it would panic.
            let _ =
                std::io::Write::write_all(&mut std::io::stderr(), format!("{error}\n").as_bytes());
        }
        #[cfg(not(unix))]
        let _ = error;
    }

    /// Call once the child has been waited for.
    pub(crate) fn finish(self) {
        #[cfg(unix)]
        if let Some(forward) = self.forward {
            forward.finish();
        }
    }
}
