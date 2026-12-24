//! A process that stays running and calls the library must not reuse an earlier `rg` lookup.
//! One test only: it sets this process's environment.

use std::fs;
use tensor_grep_rs::rg_passthrough::ripgrep_is_available;

#[test]
fn a_repository_that_appears_later_is_seen_by_the_next_lookup() {
    let dir = tempfile::tempdir().unwrap();
    let tree = dir.path().join("tree");
    let tools = tree.join("tools");
    let searched = tree.join("src");
    fs::create_dir_all(&tools).unwrap();
    fs::create_dir_all(&searched).unwrap();
    let rg = tools.join(if cfg!(windows) { "rg.exe" } else { "rg" });
    // The lookup never starts it, so it only has to look like a program.
    fs::write(&rg, "").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&rg, fs::Permissions::from_mode(0o755)).unwrap();
    }
    for name in ["TG_RG_PATH", "TG_RG_BINARY", "TG_DISABLE_RG"] {
        std::env::remove_var(name);
    }
    std::env::set_var("PATH", &tools);
    let searched = [searched.to_str().unwrap().to_string()];

    assert!(
        ripgrep_is_available(&searched),
        "outside any repository it counts"
    );
    fs::create_dir(tree.join(".git")).unwrap();
    assert!(
        !ripgrep_is_available(&searched),
        "it is now inside the searched repository"
    );
}
