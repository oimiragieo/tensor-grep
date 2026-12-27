use std::fs;
use std::process::Command;

use tempfile::tempdir;

fn tg() -> Command {
    Command::new(env!("CARGO_BIN_EXE_tg"))
}

#[test]
fn gitignore_bare_search() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join(".gitignore"), "ignored_dir/\n").unwrap();
    fs::create_dir(dir.path().join("ignored_dir")).unwrap();
    fs::write(
        dir.path().join("ignored_dir").join("secret.py"),
        "TOKEN = 'needle'\n",
    )
    .unwrap();
    fs::write(dir.path().join("visible.py"), "TOKEN = 'needle'\n").unwrap();

    // Bare `tg <pattern> .` must respect `.gitignore` on both default and `--cpu` paths.
    for extra in [&[][..], &["--cpu"][..]] {
        let mut args = vec!["needle", "."];
        args.extend_from_slice(extra);
        let output = tg().current_dir(dir.path()).args(&args).output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        if extra.contains(&"--cpu") && stderr.contains("requires the native extension on Windows") {
            continue;
        }
        assert!(
            output.status.success(),
            "args={args:?} status={:?}\nstdout={stdout}\nstderr={stderr}",
            output.status.code()
        );
        assert!(
            stdout.contains("visible.py"),
            "args={args:?} expected visible.py in stdout: {stdout}"
        );
        assert!(
            !stdout.contains("secret.py"),
            "args={args:?} must exclude .gitignored ignored_dir/secret.py: {stdout}"
        );
    }

    // Passing `--no-ignore` must include `ignored_dir/secret.py`.
    for extra in [&["--no-ignore"][..], &["--cpu", "--no-ignore"][..]] {
        let mut args = vec!["needle", "."];
        args.extend_from_slice(extra);
        let output = tg().current_dir(dir.path()).args(&args).output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        if extra.contains(&"--cpu") && stderr.contains("requires the native extension on Windows") {
            continue;
        }
        assert!(
            output.status.success(),
            "args={args:?} status={:?}\nstdout={stdout}\nstderr={stderr}",
            output.status.code()
        );
        assert!(
            stdout.contains("visible.py") && stdout.contains("secret.py"),
            "args={args:?} expected both visible.py and secret.py in stdout: {stdout}"
        );
    }

    // Passing `--no-ignore --ignore` must honor the last flag (`--ignore`) and exclude secret.py.
    for extra in [
        &["--no-ignore", "--ignore"][..],
        &["--cpu", "--no-ignore", "--ignore"][..],
    ] {
        let mut args = vec!["needle", "."];
        args.extend_from_slice(extra);
        let output = tg().current_dir(dir.path()).args(&args).output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        if extra.contains(&"--cpu") && stderr.contains("requires the native extension on Windows") {
            continue;
        }
        assert!(
            output.status.success(),
            "args={args:?} status={:?}\nstdout={stdout}\nstderr={stderr}",
            output.status.code()
        );
        assert!(
            stdout.contains("TOKEN = 'needle'") && !stdout.contains("secret.py"),
            "args={args:?} --no-ignore --ignore must honor final --ignore: {stdout}"
        );
    }

    // Inverse ordering `--ignore --no-ignore` must honor final `--no-ignore` across all routes,
    // including when `=` options precede the flags.
    for extra in [
        &["needle", ".", "--ignore", "--no-ignore"][..],
        &["needle", ".", "--cpu", "--ignore", "--no-ignore"][..],
        &["search", "-F", "--ignore", "--no-ignore", "needle", "."][..],
        &[
            "search",
            "--format=rg",
            "--ignore",
            "--no-ignore",
            "needle",
            ".",
        ][..],
    ] {
        let output = tg().current_dir(dir.path()).args(extra).output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        if extra.contains(&"--cpu") && stderr.contains("requires the native extension on Windows") {
            continue;
        }
        assert!(
            output.status.success(),
            "args={extra:?} status={:?}\nstdout={stdout}\nstderr={stderr}",
            output.status.code()
        );
        assert!(
            stdout.contains("visible.py") && stdout.contains("secret.py"),
            "args={extra:?} --ignore --no-ignore must honor final --no-ignore: {stdout}"
        );
    }
}

#[test]
fn the_last_ignore_flag_wins() {
    let dir = tempdir().unwrap();
    fs::create_dir(dir.path().join(".git")).unwrap();
    fs::write(dir.path().join(".gitignore"), "git.txt\n").unwrap();
    fs::write(dir.path().join(".ignore"), "dot.txt\n").unwrap();
    for name in ["git.txt", "dot.txt", "plain.txt"] {
        fs::write(dir.path().join(name), "needle\n").unwrap();
    }
    for (flags, git, dot) in [
        (["--ignore-vcs", "--no-ignore"], true, true),
        (["--no-ignore", "--ignore-vcs"], false, true),
        (["--no-ignore-vcs", "--ignore"], false, false),
        (["--no-ignore-dot", "--ignore"], false, false),
        (["--ignore", "--no-ignore-vcs"], true, false),
        (["-u", "--ignore"], false, false),
        (["-u", "--ignore-vcs"], false, true),
    ] {
        let output = tg()
            .current_dir(dir.path())
            .arg("search")
            .args(flags)
            .args(["needle", "."])
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let seen = ["git.txt", "dot.txt", "plain.txt"].map(|name| stdout.contains(name));
        assert_eq!(seen, [git, dot, true], "{flags:?}: {output:?}");
    }
}

#[test]
fn the_last_case_or_output_mode_flag_wins() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.txt"), "needle needle\nNEEDLE\n").unwrap();
    fs::write(dir.path().join("b.txt"), "nothing\n").unwrap();
    for (flags, pattern, expected) in [
        (&["-S", "-i", "-c"][..], "Needle", "a.txt:2"),
        (&["-i", "-S", "-c"][..], "Needle", ""),
        (&["-i", "-s", "-c"][..], "needle", "a.txt:1"),
        (&["-is", "-c"][..], "needle", "a.txt:1"),
        (&["-l", "-c"][..], "needle", "a.txt:1"),
        (&["-c", "-l"][..], "needle", "a.txt"),
        (&["-c", "--count-matches"][..], "needle", "a.txt:2"),
        (&["--count-matches", "-c"][..], "needle", "a.txt:1"),
        (&["-l", "--files-without-match"][..], "needle", "b.txt"),
        (&["-a", "-a", "-c"][..], "needle", "a.txt:1"),
    ] {
        let output = tg()
            .current_dir(dir.path())
            .arg("search")
            .args(flags)
            .arg(pattern)
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert_eq!(stdout.trim_end(), expected, "{flags:?}: {output:?}");
    }
}

#[test]
fn the_last_flags_of_a_cluster_keep_their_meaning() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.txt"), "needle\nNEEDLE\n").unwrap();
    for (args, expected) in [
        (
            &["search", "--json", "-iU", r"needle\nneedle", "."][..],
            r#""total_matches":1"#,
        ),
        (&["needle", "a.txt", "-NA1"][..], "NEEDLE"),
    ] {
        let output = tg().current_dir(dir.path()).args(args).output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout).replace(": ", ":");
        assert!(stdout.contains(expected), "{args:?}: {output:?}");
    }
}
