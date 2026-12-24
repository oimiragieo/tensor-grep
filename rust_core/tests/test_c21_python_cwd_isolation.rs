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
