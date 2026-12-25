//! The Python that native `tg` starts must not import modules from the current directory.

use std::fs;
use std::path::Path;
use std::process::Command;

/// Plant `module` in an otherwise ordinary directory, run `tg` there, and report whether it ran.
fn imported_from_cwd(module: &str, args: &[&str]) -> bool {
    let dir = tempfile::tempdir().unwrap();
    let marker = dir.path().join("marker");
    let planted = format!("open({:?}, 'w').close()\n", marker.to_str().unwrap());
    let file = dir.path().join(module);
    fs::create_dir_all(file.parent().unwrap()).unwrap();
    fs::write(&file, planted).unwrap();
    fs::write(dir.path().join("app.log"), "ERROR disk full\n").unwrap();
    // `defs` exits 1 without a definition to find.
    fs::write(dir.path().join("app.py"), "class Name:\n    pass\n").unwrap();

    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .current_dir(dir.path())
        .env_remove("PYTHONPATH")
        .env_remove("PYTHONSAFEPATH")
        .args(args)
        .output()
        .expect("tg must run");

    let ran = Path::new(&marker).exists();
    assert!(
        ran || output.status.success(),
        "{module} {args:?}: {output:?}"
    );
    ran
}

#[test]
fn a_passthrough_command_does_not_import_from_the_current_directory() {
    for module in ["tensor_grep/__init__.py", "json.py"] {
        assert!(
            !imported_from_cwd(module, &["defs", ".", "Name"]),
            "{module}"
        );
    }
}

#[test]
fn a_sidecar_command_does_not_import_from_the_current_directory() {
    for module in ["tensor_grep/__init__.py", "json.py"] {
        assert!(
            !imported_from_cwd(module, &["classify", "app.log"]),
            "{module}"
        );
    }
}

/// Whether a `json.py` in the current directory ran under this `PYTHONPATH`. `{src}` stands for an
/// absolute entry, which must keep working: without it there is no `tensor_grep` to run.
fn imported_through_pythonpath(tg: &Path, value: &str) -> bool {
    let src = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .join("src");
    let separator = if cfg!(windows) { ";" } else { ":" };
    // The separator first: a Windows source path has a drive colon of its own.
    let value = value
        .replace(':', separator)
        .replace("{src}", src.to_str().unwrap());
    let dir = tempfile::tempdir().unwrap();
    let marker = dir.path().join("marker");
    let planted = format!("open({:?}, 'w').close()\n", marker.to_str().unwrap());
    fs::write(dir.path().join("json.py"), planted).unwrap();
    fs::write(dir.path().join("app.py"), "class Name:\n    pass\n").unwrap();

    let output = Command::new(tg)
        .current_dir(dir.path())
        .env("PYTHONPATH", &value)
        .env_remove("PYTHONSAFEPATH")
        .args(["defs", ".", "Name"])
        .output()
        .expect("tg must run");

    let ran = marker.exists();
    assert!(ran || output.status.success(), "{value}: {output:?}");
    ran
}

#[test]
fn an_installed_tg_passes_on_no_pythonpath_entry_from_the_current_directory() {
    // A copy outside the checkout has no source folder of its own to add.
    let home = tempfile::tempdir().unwrap();
    let tg = home
        .path()
        .join(format!("tg{}", std::env::consts::EXE_SUFFIX));
    // Linux cannot start a copy while another test's child still holds it open for writing.
    fs::hard_link(env!("CARGO_BIN_EXE_tg"), &tg)
        .or_else(|_| fs::copy(env!("CARGO_BIN_EXE_tg"), &tg).map(drop))
        .unwrap();

    let ran: Vec<&str> = ["{src}:", ":{src}", "{src}::{src}", ".:{src}"]
        .into_iter()
        .filter(|value| imported_through_pythonpath(&tg, value))
        .collect();
    assert!(ran.is_empty(), "{ran:?}");
}

#[test]
fn a_developer_tg_passes_on_no_relative_pythonpath_entry() {
    let tg = Path::new(env!("CARGO_BIN_EXE_tg"));
    assert!(!imported_through_pythonpath(tg, ".:{src}"));
}
