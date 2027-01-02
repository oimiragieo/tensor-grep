//! Pass Ctrl-C and the other ending signals on to a child in its own process group, so that the
//! child can clean up and does not outlive `tg`.
//!
//! The terminal signals only `tg`'s group. The handler records and forwards; `tg` dies of the
//! signal once the child has been waited for.

use std::sync::atomic::{AtomicI32, AtomicUsize, Ordering};

const SIGNALS: [libc::c_int; 4] = [libc::SIGINT, libc::SIGQUIT, libc::SIGTERM, libc::SIGHUP];
/// Two polite requests, because an interrupted undo first puts its files back.
const KILL_AT: usize = 3;

static GROUP: AtomicI32 = AtomicI32::new(0); // 0 = nobody is waiting
static SEEN: AtomicI32 = AtomicI32::new(0);
static COUNT: AtomicUsize = AtomicUsize::new(0);

// Only async-signal-safe calls in here: atomics and kill.
extern "C" fn forward(signal: libc::c_int) {
    SEEN.store(signal, Ordering::SeqCst);
    let count = COUNT.fetch_add(1, Ordering::SeqCst) + 1;
    let group = GROUP.load(Ordering::SeqCst);
    if group > 0 {
        let signal = if count < KILL_AT {
            signal
        } else {
            libc::SIGKILL
        };
        unsafe { libc::kill(-group, signal) };
    }
}

/// Forwards while alive. Only one at a time: a second concurrent child is not covered.
pub(crate) struct SignalForward([libc::sigaction; 4]);

impl SignalForward {
    // shortcut: a signal between the spawn and this call still ends tg alone; install the
    // handler before the spawn if that window of a few milliseconds ever matters
    pub(crate) fn to_group(leader: libc::pid_t) -> Option<Self> {
        GROUP
            .compare_exchange(0, leader, Ordering::SeqCst, Ordering::SeqCst)
            .ok()?;
        SEEN.store(0, Ordering::SeqCst);
        COUNT.store(0, Ordering::SeqCst);
        Some(Self(SIGNALS.map(|signal| unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = forward as *const () as libc::sighandler_t;
            action.sa_flags = libc::SA_RESTART;
            libc::sigemptyset(&mut action.sa_mask);
            let mut previous: libc::sigaction = std::mem::zeroed();
            libc::sigaction(signal, std::ptr::null(), &mut previous);
            // A signal that was ignored (nohup) stays ignored.
            if previous.sa_sigaction != libc::SIG_IGN {
                libc::sigaction(signal, &action, std::ptr::null_mut());
            }
            previous
        })))
    }

    /// Call once the child has been waited for. Ends `tg` with the signal it got, if any.
    pub(crate) fn finish(self) {
        drop(self); // from here on a signal has its usual effect
        let signal = SEEN.load(Ordering::SeqCst);
        if signal != 0 {
            unsafe {
                libc::signal(signal, libc::SIG_DFL);
                libc::raise(signal);
            }
            // Reached only where the signal cannot kill us, e.g. as PID 1 of a container.
            std::process::exit(128 + signal);
        }
    }
}

impl Drop for SignalForward {
    fn drop(&mut self) {
        for (signal, previous) in SIGNALS.into_iter().zip(&self.0) {
            unsafe { libc::sigaction(signal, previous, std::ptr::null_mut()) };
        }
        GROUP.store(0, Ordering::SeqCst);
    }
}
