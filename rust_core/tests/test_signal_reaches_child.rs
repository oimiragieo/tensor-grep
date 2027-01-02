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
    tg.process_group(0)
        .args(command.split(' '))
        .current_dir(dir)
        .env("TG_SIDECAR_PYTHON", &script)
        .env("T", dir)
        .stdout(Stdio::null())
        .stderr(fs::File::create(dir.join("stderr")).unwrap())
        .envs(
            command
                .ends_with("slow")
                .then_some(("TG_PASSTHROUGH_TIMEOUT_MS", "2000")),
        )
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

/// A real Python with the real entry and signal handlers; the command behind them only waits,
/// and cleans up the way the checkpoint undo does: on an exception.
fn start_real_python(dir: &Path, command: &str, ignored: Option<i32>) -> Child {
    let package = dir.join("tensor_grep");
    fs::create_dir_all(package.join("cli")).unwrap();
    fs::write(package.join("__init__.py"), "").unwrap();
    fs::write(package.join("cli/__init__.py"), "").unwrap();
    let entry = Path::new(env!("CARGO_MANIFEST_DIR")).join("../src/tensor_grep/__main__.py");
    fs::copy(entry, package.join("__main__.py")).unwrap();
    let handlers =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../src/tensor_grep/cli/signal_cleanup.py");
    fs::copy(handlers, package.join("cli/signal_cleanup.py")).unwrap();
    fs::write(
        package.join("cli/bootstrap.py"),
        r#"import os, pathlib, sys, time
from tensor_grep.cli import signal_cleanup
def main_entry():
    signal_cleanup.install(sys.argv[1:])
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

#[test]
fn a_child_that_writes_files_is_never_killed_by_tg() {
    let dir = tempfile::tempdir().unwrap();
    let body =
        "#!/bin/sh\ntrap '' INT TERM\necho $$ > \"$T/pid.new\"\nmv \"$T/pid.new\" \"$T/pid\"\n\
                n=0\nwhile [ $n -lt 300 ]; do sleep 0.1; n=$((n + 1)); done\n";
    let mut tg = run(dir.path(), body, "checkpoint undo x", None);
    let child = child_pid(dir.path());
    for _ in 0..4 {
        unsafe { libc::kill(tg.id() as i32, libc::SIGINT) };
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(tg.try_wait().unwrap().is_none() && !is_gone(child));
    unsafe { libc::kill(tg.id() as i32, libc::SIGQUIT) };
    assert_eq!(ended(&mut tg).signal(), Some(libc::SIGQUIT));
    until("the child ends", || is_gone(child).then_some(()));
}

#[test]
fn tg_waits_for_the_rollback_of_a_policy_run_after_a_terminal_signal() {
    let command = "run --lang python --rewrite y --apply --policy p.json x .";
    for signal in [libc::SIGINT, libc::SIGHUP, libc::SIGTERM] {
        let dir = tempfile::tempdir().unwrap();
        let mut tg = start_real_python(dir.path(), command, None);
        let child = child_pid(dir.path());
        // A terminal signals the whole group, which `run` leads here; SIGTERM goes to tg alone.
        let target = tg.id() as i32;
        let target = if signal == libc::SIGTERM {
            target
        } else {
            -target
        };
        unsafe { libc::kill(target, signal) };
        assert_eq!(ended(&mut tg).signal(), Some(signal));
        assert!(
            dir.path().join("cleaned").exists(),
            "tg did not wait for the rollback"
        );
        until("the child ends", || is_gone(child).then_some(()));
    }
}

/// The native `tg run --apply` with a check that is still running when the signal comes.
#[test]
fn an_interrupted_native_apply_is_rolled_back() {
    for signal in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
        let dir = tempfile::tempdir().unwrap();
        let source = dir.path().join("a.py");
        fs::write(&source, "def f(x):\n    return x\n").unwrap();
        let check = dir.path().join("check.sh");
        fs::write(&check, "#!/bin/sh\ntouch started\nexec sleep 30\n").unwrap();
        let mut tg = Command::new(env!("CARGO_BIN_EXE_tg"))
            .args([
                "run",
                "--lang",
                "python",
                "--rewrite",
                "return 0",
                "--apply",
            ])
            .args(["--lint-cmd", "sh check.sh", "return x", "."])
            .current_dir(dir.path())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0)
            .spawn()
            .unwrap();
        until("the check starts", || {
            dir.path().join("started").exists().then_some(())
        });
        assert!(fs::read_to_string(&source).unwrap().contains("return 0"));
        unsafe { libc::kill(tg.id() as i32, signal) };
        unsafe { libc::kill(tg.id() as i32, signal) };
        assert_eq!(ended(&mut tg).signal(), Some(signal));
        let mut out = String::new();
        std::io::Read::read_to_string(&mut tg.stdout.take().unwrap(), &mut out).unwrap();
        assert!(!out.contains("exceeded"), "{out}");
        assert_eq!(
            fs::read_to_string(&source).unwrap(),
            "def f(x):\n    return x\n"
        );
        let mut said = String::new();
        std::io::Read::read_to_string(&mut tg.stderr.take().unwrap(), &mut said).unwrap();
        assert!(said.contains("putting files back"), "{said}");
        assert!(said.contains("Ctrl+\\"), "{said}");
    }
}

#[test]
fn a_rollback_that_reaches_the_time_limit_is_reported() {
    let dir = tempfile::tempdir().unwrap();
    let body = "#!/bin/sh\ntrap '' INT\necho $$ > \"$T/pid.new\"\nmv \"$T/pid.new\" \"$T/pid\"\n\
                n=0\nwhile [ $n -lt 300 ]; do sleep 0.1; n=$((n + 1)); done\n";
    let mut tg = run(dir.path(), body, "checkpoint undo slow", None);
    child_pid(dir.path());
    unsafe { libc::kill(tg.id() as i32, libc::SIGINT) };
    assert_eq!(ended(&mut tg).signal(), Some(libc::SIGINT));
    let said = fs::read_to_string(dir.path().join("stderr")).unwrap();
    for part in [
        "timed out after 2000 ms",
        "may still be changed",
        "checkpoints/saved",
    ] {
        assert!(said.contains(part), "{said}");
    }
}
