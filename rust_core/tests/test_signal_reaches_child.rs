//! A terminal sends Ctrl-C to `tg` only, because its Python child has its own process group.
#![cfg(unix)]

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::Path;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

fn start(dir: &Path, on_signal: &str) -> Child {
    let body = format!(
        "#!/bin/sh\ntrap '{on_signal}' INT TERM\necho $$ > \"$T/pid.new\"\nmv \"$T/pid.new\" \"$T/pid\"\n\
         n=0\nwhile [ $n -lt 300 ]; do sleep 0.1; n=$((n + 1)); done\n"
    );
    run(dir, &body, "doctor", None)
}

/// Starts `tg <command>` with `script` as its Python; `ignored` is ignored from the start.
fn run(dir: &Path, body: &str, command: &str, ignored: Option<i32>) -> Child {
    let script = dir.join("python.sh");
    fs::write(&script, body).unwrap();
    fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
    let mut tg = Command::new(env!("CARGO_BIN_EXE_tg"));
    if let Some(signal) = ignored {
        unsafe {
            tg.pre_exec(move || {
                libc::signal(signal, libc::SIG_IGN);
                Ok(())
            });
        }
    }
    tg.arg(command)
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

/// A real Python with the real `tensor_grep/__main__.py`; the command behind it only waits,
/// and cleans up the way the checkpoint undo does: on an exception.
fn start_real_python(dir: &Path, command: &str, ignored: Option<i32>) -> Child {
    let package = dir.join("tensor_grep");
    fs::create_dir_all(package.join("cli")).unwrap();
    fs::write(package.join("__init__.py"), "").unwrap();
    fs::write(package.join("cli/__init__.py"), "").unwrap();
    let entry = Path::new(env!("CARGO_MANIFEST_DIR")).join("../src/tensor_grep/__main__.py");
    fs::copy(entry, package.join("__main__.py")).unwrap();
    fs::write(
        package.join("cli/bootstrap.py"),
        r#"import os, pathlib, time
def main_entry():
    d = pathlib.Path(os.environ["T"])
    try:
        (d / "pid.new").write_text(str(os.getpid()))
        (d / "pid.new").rename(d / "pid")
        time.sleep(30)
    except BaseException:
        time.sleep(0.5)
        (d / "cleaned").write_text("ok")
        raise
"#,
    )
    .unwrap();
    let body = "#!/bin/sh\nPYTHONPATH=\"$T\" PYTHONDONTWRITEBYTECODE=1 exec python3 \"$@\"\n";
    run(dir, body, command, ignored)
}

#[test]
fn a_real_python_child_cleans_up_on_sigterm_and_sighup() {
    // SIGINT ignored is what a script's `tg ... &` starts with.
    for (signal, ignored) in [
        (libc::SIGTERM, None),
        (libc::SIGHUP, None),
        (libc::SIGTERM, Some(libc::SIGINT)),
        (libc::SIGHUP, Some(libc::SIGINT)),
    ] {
        let dir = tempfile::tempdir().unwrap();
        let mut tg = start_real_python(dir.path(), "doctor", ignored);
        let child = child_pid(dir.path());
        unsafe { libc::kill(tg.id() as i32, signal) };
        assert_eq!(ended(&mut tg).signal(), Some(signal));
        assert!(
            dir.path().join("cleaned").exists(),
            "Python died without cleaning up on signal {signal}"
        );
        assert!(is_gone(child), "the child outlived tg");
    }
}

#[test]
fn a_signal_ignored_at_start_stays_ignored() {
    let dir = tempfile::tempdir().unwrap();
    let mut tg = start_real_python(dir.path(), "doctor", Some(libc::SIGHUP));
    let child = child_pid(dir.path());
    unsafe {
        libc::kill(tg.id() as i32, libc::SIGHUP);
        libc::kill(child, libc::SIGHUP);
    }
    std::thread::sleep(Duration::from_secs(1));
    assert!(tg.try_wait().unwrap().is_none() && !is_gone(child));
    unsafe { libc::kill(tg.id() as i32, libc::SIGTERM) };
    assert_eq!(ended(&mut tg).signal(), Some(libc::SIGTERM));
}

#[test]
fn sigterm_reaches_a_server_child_that_shares_the_group_of_tg() {
    let dir = tempfile::tempdir().unwrap();
    let mut tg = start_real_python(dir.path(), "mcp", None);
    let child = child_pid(dir.path());
    unsafe { libc::kill(tg.id() as i32, libc::SIGTERM) };
    assert_eq!(ended(&mut tg).signal(), Some(libc::SIGTERM));
    until("the server child ends", || is_gone(child).then_some(()));
}
