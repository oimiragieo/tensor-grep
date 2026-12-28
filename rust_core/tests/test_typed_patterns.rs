//! `tg search -f -` typed at a real terminal: tg waits, the Python child may read, Ctrl-C ends all.
#![cfg(unix)]

use std::fs::{self, File};
use std::io::{Read, Write};
use std::os::fd::{FromRawFd, OwnedFd};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

fn open_pty() -> (File, OwnedFd) {
    let (mut master, mut slave) = (0, 0);
    let opened = unsafe {
        libc::openpty(
            &mut master,
            &mut slave,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    };
    assert_eq!(opened, 0, "openpty failed");
    // No tg may inherit either end, or the terminal never closes. Stdio still passes the slave on.
    unsafe {
        libc::fcntl(master, libc::F_SETFD, libc::FD_CLOEXEC);
        libc::fcntl(slave, libc::F_SETFD, libc::FD_CLOEXEC);
        (File::from_raw_fd(master), OwnedFd::from_raw_fd(slave))
    }
}

/// Start tg on a new controlling terminal, wait past both time limits, then type `keys`.
fn type_at_terminal(keys: &[u8]) -> Option<(Option<i32>, String)> {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
    let python = repo.join(".venv/bin/python");
    let has_rg = Command::new("rg").arg("--version").output().is_ok();
    if !python.exists() || !has_rg {
        eprintln!("skipped: needs .venv and rg");
        return None;
    }
    let dir = tempfile::tempdir().unwrap();
    let corpus = dir.path().join("corpus.txt");
    fs::write(&corpus, "haystack needle here\n").unwrap();
    let (mut master, slave) = open_pty();

    let mut command = Command::new(env!("CARGO_BIN_EXE_tg"));
    command
        .args(["search", "-f", "-"])
        .arg(&corpus)
        .env("TG_SIDECAR_PYTHON", &python)
        .env("PYTHONPATH", repo.join("src"))
        .env("TG_PASSTHROUGH_TIMEOUT_MS", "1000")
        .env("TG_RG_TIMEOUT_SECONDS", "1")
        .env_remove("TG_SIDECAR_TIMEOUT_MS")
        .stdin(Stdio::from(slave.try_clone().unwrap()))
        .stdout(Stdio::from(slave.try_clone().unwrap()))
        .stderr(Stdio::from(slave));
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() < 0 || libc::ioctl(0, libc::TIOCSCTTY as _, 0) < 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = command.spawn().unwrap();
    drop(command); // closes this process's copies of the terminal

    let mut reading = master.try_clone().unwrap();
    let (sender, receiver) = mpsc::channel();
    thread::spawn(move || {
        let mut output = Vec::new();
        let mut chunk = [0_u8; 4096];
        // Ends (end of file, or EIO on Linux) only when every process tg started is gone.
        while let Ok(read @ 1..) = reading.read(&mut chunk) {
            output.extend_from_slice(&chunk[..read]);
        }
        let _ = sender.send(String::from_utf8_lossy(&output).into_owned());
    });

    thread::sleep(Duration::from_secs(4));
    assert!(
        child.try_wait().unwrap().is_none(),
        "tg ended before anything was typed"
    );
    master.write_all(keys).unwrap();
    let deadline = Instant::now() + Duration::from_secs(20);
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if Instant::now() > deadline {
            unsafe { libc::killpg(child.id() as libc::pid_t, libc::SIGKILL) };
            panic!("tg did not end");
        }
        thread::sleep(Duration::from_millis(50));
    };
    let output = receiver
        .recv_timeout(Duration::from_secs(10))
        .expect("a child outlived tg");
    Some((status.code(), output))
}

#[test]
fn typed_patterns_are_waited_for() {
    let Some((code, output)) = type_at_terminal(b"needle\n\x04") else {
        return;
    };
    assert_eq!(code, Some(0), "{output}");
    assert!(output.contains("needle here"), "{output}");
}

#[test]
fn ctrl_c_ends_everything() {
    let Some((code, output)) = type_at_terminal(b"\x03") else {
        return;
    };
    assert_ne!(code, Some(0), "{output}");
    assert_ne!(code, Some(124), "{output}");
}
