//! macOS ships `/tmp`, `/var` and `/etc` as root-owned links into `/private`. Anchored paths must
//! accept those three and keep refusing every link a normal user can make. Linux is the control.
#![cfg(unix)]

use std::os::unix::fs::symlink;

use tensor_grep_rs::safe_write::{write_bytes_refuse_symlink, AnchoredDirectory};

#[test]
fn a_link_made_by_a_user_is_still_refused_below_a_system_folder() {
    let root = tempfile::tempdir_in("/tmp").unwrap();
    let real = root.path().join("real");
    std::fs::create_dir(&real).unwrap();
    // Positive control: without it, "everything is refused" would also pass.
    write_bytes_refuse_symlink(&real.join("f"), b"ok").unwrap();

    // The second name shows that only the fixed top-level links are trusted, not their names.
    for name in ["link", "tmp"] {
        let link = root.path().join(name);
        symlink(&real, &link).unwrap();
        assert!(AnchoredDirectory::open(&link).is_err(), "{name}");
        assert!(write_bytes_refuse_symlink(&link.join("f"), b"redirected").is_err());
    }
    assert_eq!(std::fs::read_to_string(real.join("f")).unwrap(), "ok");
}

#[cfg(target_os = "macos")]
#[test]
fn the_short_and_private_spellings_of_a_system_path_name_the_same_file() {
    use std::path::Path;
    use tensor_grep_rs::safe_write::{read_utf8_regular_file, AnchoredTarget};

    for link in ["/tmp", "/var", "/etc"] {
        AnchoredDirectory::open(Path::new(link)).unwrap_or_else(|err| panic!("{link}: {err:#}"));
    }
    let root = tempfile::tempdir_in("/tmp").unwrap();
    let short = root.path().join("f.txt");
    let private = Path::new("/private").join(short.strip_prefix("/").unwrap());
    write_bytes_refuse_symlink(&short, b"one").unwrap();
    assert_eq!(read_utf8_regular_file(&private, 64).unwrap(), "one");
    let identity = |path: &Path| {
        AnchoredTarget::open(path)
            .unwrap()
            .authorization_identity()
            .unwrap()
    };
    assert_eq!(identity(&short), identity(&private));
}
