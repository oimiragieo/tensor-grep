//! Off Windows, native `tg run --checkpoint` is refused before anything is planned.
#![cfg(not(windows))]

use std::fs;
use std::process::Command;

#[test]
fn checkpoint_is_refused_before_any_plan() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("app.py");
    fs::write(&source, "f(1)\n").unwrap();
    // The last pattern matches nothing: an attempt to plan first would end with "no matches".
    for pattern in ["f($A)", "nothing($A)"] {
        let output = Command::new(env!("CARGO_BIN_EXE_tg"))
            .current_dir(dir.path())
            .args(["run", "--lang", "python", "-p", pattern, "-r", "g($A)"])
            .args(["--apply", "--checkpoint", "."])
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);

        assert_eq!(output.status.code(), Some(2), "{pattern}: {stderr}");
        assert!(
            stderr.contains("run `tg checkpoint create` first, then repeat without --checkpoint"),
            "{pattern}: {stderr}"
        );
        assert_eq!(fs::read_to_string(&source).unwrap(), "f(1)\n", "{pattern}");
    }
}
