//! Pass ending signals on to the Python child, so that it can clean up and does not outlive `tg`.
//!
//! The handler records and forwards; `tg` dies of the signal once the child has been waited for.
//! Python turns `SIGTERM` and `SIGHUP` into an exception in `tensor_grep/cli/signal_cleanup.py`.

use std::sync::atomic::{AtomicBool, AtomicI32, AtomicUsize, Ordering};

/// For a child in its own process group, which the terminal's signals do not reach.
const GROUP_SIGNALS: &[libc::c_int] = &[libc::SIGINT, libc::SIGQUIT, libc::SIGTERM, libc::SIGHUP];
/// For a child in `tg`'s group: the terminal signals it directly, so only `SIGTERM`, which no
/// terminal sends, is passed on. A child that writes files is also waited for after the others.
const SHARED_GROUP_SIGNALS: &[libc::c_int] = &[libc::SIGTERM];
const SHARED_GROUP_WAITED: &[libc::c_int] = &[libc::SIGTERM, libc::SIGINT, libc::SIGHUP];
/// Two polite requests before `SIGKILL`. Not used for a child that may be putting files back.
const KILL_AT: usize = 3;

static TARGET: AtomicI32 = AtomicI32::new(0); // for kill(2); 0 = nobody is waiting
static SEEN: AtomicI32 = AtomicI32::new(0);
static COUNT: AtomicUsize = AtomicUsize::new(0);
static ESCALATE: AtomicBool = AtomicBool::new(false);

// Only async-signal-safe calls in here: atomics and kill.
extern "C" fn forward(signal: libc::c_int) {
    SEEN.store(signal, Ordering::SeqCst);
    let count = COUNT.fetch_add(1, Ordering::SeqCst) + 1;
    let target = TARGET.load(Ordering::SeqCst);
    // A child in tg's group (target > 0) has every terminal signal already.
    if target < 0 || (target > 0 && signal == libc::SIGTERM) {
        let signal = if count >= KILL_AT && ESCALATE.load(Ordering::SeqCst) {
            libc::SIGKILL
        } else {
            signal
        };
        unsafe { libc::kill(target, signal) };
    }
}

/// Forwards while alive. Only one at a time: a second concurrent child is not covered.
pub(crate) struct SignalForward(Vec<(libc::c_int, libc::sigaction)>);

impl SignalForward {
    // shortcut: a signal between the spawn and this call still ends tg alone; install the
    // handler before the spawn if that window of a few milliseconds ever matters
    pub(crate) fn to_group(leader: libc::pid_t, escalate: bool) -> Option<Self> {
        Self::start(-leader, GROUP_SIGNALS, escalate)
    }

    pub(crate) fn to_shared_group_child(pid: libc::pid_t, writes: bool) -> Option<Self> {
        if writes {
            Self::start(pid, SHARED_GROUP_WAITED, false)
        } else {
            Self::start(pid, SHARED_GROUP_SIGNALS, true)
        }
    }

    fn start(target: libc::pid_t, signals: &[libc::c_int], escalate: bool) -> Option<Self> {
        TARGET
            .compare_exchange(0, target, Ordering::SeqCst, Ordering::SeqCst)
            .ok()?;
        SEEN.store(0, Ordering::SeqCst);
        COUNT.store(0, Ordering::SeqCst);
        ESCALATE.store(escalate, Ordering::SeqCst);
        let previous = signals.iter().map(|&signal| unsafe {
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
            (signal, previous)
        });
        Some(Self(previous.collect()))
    }

    /// Whether a signal arrived, so that `finish` will end `tg`.
    pub(crate) fn signalled(&self) -> bool {
        COUNT.load(Ordering::SeqCst) > 0
    }

    /// Call once the child has been waited for. Ends `tg` with the signal it got, if any.
    pub(crate) fn finish(self) {
        drop(self); // from here on a signal has its usual effect
        let signal = SEEN.load(Ordering::SeqCst);
        if signal != 0 {
            end_by(signal);
        }
    }
}

pub(crate) fn end_by(signal: libc::c_int) -> ! {
    unsafe {
        libc::signal(signal, libc::SIG_DFL);
        libc::raise(signal);
    }
    // Reached only where the signal cannot kill us, e.g. as PID 1 of a container.
    std::process::exit(128 + signal);
}

impl Drop for SignalForward {
    fn drop(&mut self) {
        for (signal, previous) in &self.0 {
            unsafe { libc::sigaction(*signal, previous, std::ptr::null_mut()) };
        }
        TARGET.store(0, Ordering::SeqCst);
    }
}
