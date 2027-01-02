//! A terminal sends Ctrl-C to `tg` only, because its Python child has its own process group.
#![cfg(unix)]

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::ExitStatusExt;
use std::path::Path;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

fn start(dir: &Path, on_signal: &str) -> Child {
    let script = dir.join("python.sh");
    let body = format!(
        "#!/bin/sh\ntrap '{on_signal}' INT TERM\necho $$ > \"$T/pid.new\"\nmv \"$T/pid.new\" \"$T/pid\"\n\
         n=0\nwhile [ $n -lt 300 ]; do sleep 0.1; n=$((n + 1)); done\n"
    );
    fs::write(&script, body).unwrap();
    fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
    Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("doctor")
        .current_dir(dir)
        .env("TG_SIDECAR_PYTHON", &script)
        .env("T", dir)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap()
}

fn until<T>(what: &str, mut probe: impl FnMut() -> Option<T>) -> T {
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        if let Some(found) = probe() {
            return found;
        }
        assert!(Instant::now() < deadline, "timed out: {what}");
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn child_pid(dir: &Path) -> i32 {
    until("the child starts", || {
        fs::read_to_string(dir.join("pid"))
            .ok()?
            .trim()
            .parse()
            .ok()
    })
}

fn ended(tg: &mut Child) -> ExitStatus {
    until("tg ends", || tg.try_wait().unwrap())
}

fn is_gone(pid: i32) -> bool {
    unsafe { libc::kill(pid, 0) != 0 }
}

#[test]
fn a_signal_to_tg_lets_the_child_clean_up_first() {
    for signal in [libc::SIGINT, libc::SIGTERM] {
        let dir = tempfile::tempdir().unwrap();
        let mut tg = start(dir.path(), "sleep 0.5; echo ok > \"$T/cleaned\"; exit 0");
        let child = child_pid(dir.path());
        unsafe { libc::kill(tg.id() as i32, signal) };
        assert_eq!(ended(&mut tg).signal(), Some(signal));
        assert!(
            dir.path().join("cleaned").exists(),
            "tg did not wait for the child"
        );
        assert!(is_gone(child), "the child outlived tg");
    }
}

#[test]
fn a_third_ctrl_c_ends_a_child_that_ignores_it() {
    let dir = tempfile::tempdir().unwrap();
    let mut tg = start(dir.path(), "echo got >> \"$T/got\"");
    let child = child_pid(dir.path());
    for count in 1..=2 {
        unsafe { libc::kill(tg.id() as i32, libc::SIGINT) };
        until("the child gets the signal", || {
            let got = fs::read_to_string(dir.path().join("got")).unwrap_or_default();
            (got.lines().count() >= count).then_some(())
        });
    }
    assert!(tg.try_wait().unwrap().is_none(), "tg gave up too early");
    unsafe { libc::kill(tg.id() as i32, libc::SIGINT) };
    assert_eq!(ended(&mut tg).signal(), Some(libc::SIGINT));
    assert!(is_gone(child), "the child outlived tg");
}
