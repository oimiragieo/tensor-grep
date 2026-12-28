use super::{
    copy_with_limit, write_bytes_refuse_symlink, AnchoredDirectory, AnchoredTarget,
    AtomicPublishStage,
};
use std::io::{Cursor, Read};
use std::path::Path;
use std::sync::mpsc;
use std::time::Duration;

fn try_directory_reparse(target: &Path, link: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink(target, link)
    }
    #[cfg(windows)]
    {
        let output = std::process::Command::new("cmd.exe")
            .args(["/C", "mklink", "/J"])
            .arg(link)
            .arg(target)
            .output()?;
        if output.status.success() {
            Ok(())
        } else {
            Err(std::io::Error::other(
                String::from_utf8_lossy(&output.stderr).into_owned(),
            ))
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (target, link);
        Err(std::io::Error::new(
            std::io::ErrorKind::Unsupported,
            "unsupported",
        ))
    }
}

#[test]
fn refuses_reparse_parent_and_preserves_ordinary_write_control() {
    let dir = tempfile::tempdir().unwrap();
    let outside = dir.path().join("outside");
    let link = dir.path().join("linked-parent");
    std::fs::create_dir(&outside).unwrap();
    let victim = outside.join("victim.py");
    std::fs::write(&victim, b"OUTSIDE_SENTINEL\n").unwrap();
    try_directory_reparse(&outside, &link).expect("directory reparse control must be available");

    let ordinary = dir.path().join("ordinary.py");
    std::fs::write(&ordinary, b"before\n").unwrap();
    write_bytes_refuse_symlink(&ordinary, b"after\n").unwrap();
    assert_eq!(std::fs::read(&ordinary).unwrap(), b"after\n");

    let result = write_bytes_refuse_symlink(&link.join("victim.py"), b"ATTACKER\n");
    assert!(result.is_err(), "parent reparse points must be refused");
    assert_eq!(std::fs::read(&victim).unwrap(), b"OUTSIDE_SENTINEL\n");
}

#[test]
fn anchored_parent_swap_is_bounded_and_never_writes_through_reparse() {
    let dir = tempfile::tempdir().unwrap();
    let parent = dir.path().join("parent");
    let moved = dir.path().join("moved-parent");
    let outside = dir.path().join("outside");
    std::fs::create_dir(&parent).unwrap();
    std::fs::create_dir(&outside).unwrap();
    std::fs::write(parent.join("victim"), b"inside-before").unwrap();
    std::fs::write(outside.join("victim"), b"OUTSIDE_SENTINEL").unwrap();
    let path = parent.join("victim");
    let (ready_tx, ready_rx) = mpsc::channel();
    let (go_tx, go_rx) = mpsc::channel();
    let worker_path = path.clone();
    let worker = std::thread::spawn(move || {
        let target = AnchoredTarget::open(&worker_path).unwrap();
        ready_tx.send(()).unwrap();
        go_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        target.write_direct(b"inside-after")
    });
    ready_rx.recv_timeout(Duration::from_secs(2)).unwrap();

    #[cfg(unix)]
    {
        std::fs::rename(&parent, &moved).unwrap();
        std::os::unix::fs::symlink(&outside, &parent).unwrap();
    }
    #[cfg(windows)]
    {
        assert!(
            std::fs::rename(&parent, &moved).is_err(),
            "retained directory handles must deny delete sharing"
        );
    }
    go_tx.send(()).unwrap();
    worker.join().unwrap().unwrap();
    assert_eq!(
        std::fs::read(outside.join("victim")).unwrap(),
        b"OUTSIDE_SENTINEL"
    );
    #[cfg(unix)]
    assert_eq!(
        std::fs::read(moved.join("victim")).unwrap(),
        b"inside-after"
    );
    #[cfg(windows)]
    assert_eq!(
        std::fs::read(parent.join("victim")).unwrap(),
        b"inside-after"
    );
}

#[test]
fn leaf_swap_to_directory_reparse_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("victim");
    let outside = dir.path().join("outside");
    std::fs::create_dir(&outside).unwrap();
    std::fs::write(&path, b"before").unwrap();
    std::fs::write(outside.join("victim"), b"OUTSIDE_SENTINEL").unwrap();
    let (ready_tx, ready_rx) = mpsc::channel();
    let (go_tx, go_rx) = mpsc::channel();
    let worker_path = path.clone();
    let worker = std::thread::spawn(move || {
        let target = AnchoredTarget::open(&worker_path).unwrap();
        ready_tx.send(()).unwrap();
        go_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        target.write_direct(b"ATTACKER")
    });
    ready_rx.recv_timeout(Duration::from_secs(2)).unwrap();
    std::fs::remove_file(&path).unwrap();
    try_directory_reparse(&outside, &path).expect("leaf reparse control must be available");
    go_tx.send(()).unwrap();
    assert!(worker.join().unwrap().is_err());
    assert_eq!(
        std::fs::read(outside.join("victim")).unwrap(),
        b"OUTSIDE_SENTINEL"
    );
}

#[test]
fn atomic_publication_replaces_regular_file_and_reports_visible_commit() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target.json");
    std::fs::write(&path, b"before").unwrap();
    let target = AnchoredTarget::open(&path).unwrap();
    target.publish_atomic(b"after").unwrap();
    assert_eq!(std::fs::read(&path).unwrap(), b"after");
}

#[test]
fn anchored_bounded_read_accepts_at_limit_and_refuses_oversized_file() {
    let dir = tempfile::tempdir().unwrap();
    let accepted = dir.path().join("accepted.json");
    std::fs::write(&accepted, b"exact").unwrap();
    assert_eq!(
        AnchoredTarget::open(&accepted)
            .unwrap()
            .read_bounded(5)
            .unwrap(),
        b"exact"
    );

    let oversized = dir.path().join("oversized.json");
    std::fs::write(&oversized, b"one byte over").unwrap();
    let error = AnchoredTarget::open(&oversized)
        .unwrap()
        .read_bounded(12)
        .expect_err("bounded read must refuse content above its limit");
    assert!(format!("{error:#}").contains("read limit"));
}

#[test]
fn atomic_new_publication_refuses_an_existing_leaf_without_changing_valid_json() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metadata.json");
    let old_json = br#"{"checkpoint_id":"unowned"}"#;
    std::fs::write(&path, old_json).unwrap();
    let target = AnchoredTarget::open(&path).unwrap();

    let failure = target
        .publish_atomic_new(br#"{"checkpoint_id":"ours"}"#)
        .expect_err("new-only publication must refuse an existing target");

    assert!(!failure.published);
    assert_eq!(target.read().unwrap(), old_json);
    let _: serde_json::Value = serde_json::from_slice(&target.read().unwrap()).unwrap();
    for entry in std::fs::read_dir(dir.path()).unwrap() {
        assert!(
            !entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".tg_tmp_"),
            "failed new-only publication must remove its temp"
        );
    }
}

#[test]
fn atomic_new_publication_creates_a_valid_leaf_when_absent() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metadata.json");
    let target = AnchoredTarget::open(&path).unwrap();
    target
        .publish_atomic_new(br#"{"checkpoint_id":"ours"}"#)
        .unwrap();
    let bytes = target.read().unwrap();
    let json: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(json["checkpoint_id"], "ours");
}

#[test]
fn atomic_prepublication_stage_faults_clean_temp_and_preserve_valid_old_json() {
    let stages = [
        AtomicPublishStage::CreateTemp,
        AtomicPublishStage::Write,
        AtomicPublishStage::Flush,
        AtomicPublishStage::Replace,
        AtomicPublishStage::Validated,
    ];
    let old_json = br#"{"records":["old"]}"#;
    let new_json = br#"{"records":["new"]}"#;

    for failed_stage in stages {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("index.json");
        std::fs::write(&path, old_json).unwrap();
        let target = AnchoredTarget::open(&path).unwrap();
        let failure = target
            .atomic_write_inner(
                new_json,
                |_| Ok(()),
                true,
                true,
                false,
                true,
                |stage| {
                    if stage == failed_stage {
                        anyhow::bail!("injected failure at {stage:?}");
                    }
                    Ok(())
                },
            )
            .expect_err("the selected stage hook must fail publication");

        assert!(
            !failure.published,
            "{failed_stage:?} must remain unpublished"
        );
        assert!(
            format!("{:#}", failure.error).contains(&format!("{failed_stage:?}")),
            "the failed stage must remain identifiable"
        );
        assert_eq!(target.read().unwrap(), old_json);
        let _: serde_json::Value = serde_json::from_slice(&target.read().unwrap()).unwrap();
        for entry in std::fs::read_dir(dir.path()).unwrap() {
            let name = entry.unwrap().file_name();
            assert!(
                !name.to_string_lossy().starts_with(".tg_tmp_"),
                "temporary publication file survived {failed_stage:?}: {name:?}"
            );
        }
    }
}

#[test]
fn atomic_parent_sync_fault_is_published_and_keeps_valid_new_json() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("index.json");
    let old_json = br#"{"records":["old"]}"#;
    let new_json = br#"{"records":["new"]}"#;
    std::fs::write(&path, old_json).unwrap();
    let target = AnchoredTarget::open(&path).unwrap();
    let failure = target
        .atomic_write_inner(
            new_json,
            |_| Ok(()),
            true,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::ParentSync {
                    anyhow::bail!("injected parent sync failure");
                }
                Ok(())
            },
        )
        .expect_err("the post-replacement parent sync hook must fail");

    assert!(failure.published);
    assert!(format!("{:#}", failure.error).contains("parent sync failure"));
    assert_eq!(target.read().unwrap(), new_json);
    let _: serde_json::Value = serde_json::from_slice(&target.read().unwrap()).unwrap();
    for entry in std::fs::read_dir(dir.path()).unwrap() {
        let name = entry.unwrap().file_name();
        assert!(!name.to_string_lossy().starts_with(".tg_tmp_"));
    }
}

/// A temp file that cannot be removed holds the new source bytes, so the error must name it.
#[cfg(windows)]
#[test]
fn atomic_refusal_names_a_temp_file_it_cannot_remove() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"before").unwrap();
    let target = AnchoredTarget::open(&path).unwrap();
    let mut mapping = None;
    let mut temp = None;
    let error = target
        .write_atomic_with_hook(b"after", |temp_path| {
            // Windows refuses to delete a file that has a mapped view.
            let file = std::fs::File::open(temp_path)?;
            mapping = Some(unsafe { memmap2::Mmap::map(&file)? });
            temp = Some(temp_path.to_path_buf());
            anyhow::bail!("injected refusal")
        })
        .unwrap_err();
    let temp = temp.expect("hook must run");
    let message = format!("{error}");
    assert!(temp.exists(), "fixture did not block the delete");
    assert!(
        message.contains(&temp.display().to_string()),
        "leftover path missing from: {message}"
    );
    drop(mapping);
}

#[test]
fn atomic_hook_parent_swap_stays_in_the_anchored_directory() {
    let dir = tempfile::tempdir().unwrap();
    let parent = dir.path().join("parent");
    let moved = dir.path().join("moved-parent");
    let outside = dir.path().join("outside");
    std::fs::create_dir(&parent).unwrap();
    std::fs::create_dir(&outside).unwrap();
    std::fs::write(parent.join("target"), b"before").unwrap();
    std::fs::write(outside.join("target"), b"OUTSIDE_SENTINEL").unwrap();
    let path = parent.join("target");
    let target = AnchoredTarget::open(&path).unwrap();
    target
        .write_atomic_with_hook(b"after", |_| {
            #[cfg(unix)]
            {
                std::fs::rename(&parent, &moved)?;
                std::os::unix::fs::symlink(&outside, &parent)?;
            }
            #[cfg(windows)]
            assert!(std::fs::rename(&parent, &moved).is_err());
            Ok(())
        })
        .unwrap();
    assert_eq!(
        std::fs::read(outside.join("target")).unwrap(),
        b"OUTSIDE_SENTINEL"
    );
    #[cfg(unix)]
    assert_eq!(std::fs::read(moved.join("target")).unwrap(), b"after");
    #[cfg(windows)]
    assert_eq!(std::fs::read(parent.join("target")).unwrap(), b"after");
}

#[test]
fn direct_write_refuses_bounded_hardlink_swap_before_truncation() {
    let dir = tempfile::tempdir().unwrap();
    let target_path = dir.path().join("target");
    let outside_path = dir.path().join("outside-sentinel");
    std::fs::write(&target_path, b"inside-before").unwrap();
    std::fs::write(&outside_path, b"OUTSIDE_SENTINEL").unwrap();

    let (ready_tx, ready_rx) = mpsc::channel();
    let (go_tx, go_rx) = mpsc::channel();
    let worker_path = target_path.clone();
    let worker = std::thread::spawn(move || {
        let target = AnchoredTarget::open(&worker_path).unwrap();
        ready_tx.send(()).unwrap();
        go_rx.recv_timeout(Duration::from_secs(5)).unwrap();
        target.write_direct(b"ATTACKER")
    });
    ready_rx.recv_timeout(Duration::from_secs(5)).unwrap();
    std::fs::remove_file(&target_path).unwrap();
    std::fs::hard_link(&outside_path, &target_path).unwrap();
    go_tx.send(()).unwrap();

    assert!(worker.join().unwrap().is_err());
    assert_eq!(std::fs::read(&outside_path).unwrap(), b"OUTSIDE_SENTINEL");
    assert_eq!(std::fs::read(&target_path).unwrap(), b"OUTSIDE_SENTINEL");

    let initially_linked = dir.path().join("initially-linked");
    std::fs::hard_link(&outside_path, &initially_linked).unwrap();
    assert!(AnchoredTarget::open(&initially_linked)
        .unwrap()
        .write_direct(b"ATTACKER")
        .is_err());
    assert_eq!(std::fs::read(&outside_path).unwrap(), b"OUTSIDE_SENTINEL");

    let ordinary = dir.path().join("ordinary");
    std::fs::write(&ordinary, b"before").unwrap();
    AnchoredTarget::open(&ordinary)
        .unwrap()
        .write_direct(b"after")
        .unwrap();
    assert_eq!(std::fs::read(&ordinary).unwrap(), b"after");
}

#[test]
fn direct_write_refuses_reused_leaf_identity_and_keeps_positive_control() {
    let dir = tempfile::tempdir().unwrap();
    let target_path = dir.path().join("target");
    let replacement_path = dir.path().join("replacement");
    std::fs::write(&target_path, b"before").unwrap();
    let target = AnchoredTarget::open(&target_path).unwrap();
    target.write_direct(b"published").unwrap();

    std::fs::write(&replacement_path, b"UNRELATED_SENTINEL").unwrap();
    std::fs::remove_file(&target_path).unwrap();
    std::fs::rename(&replacement_path, &target_path).unwrap();
    let replacement = std::fs::File::open(&target_path).unwrap();
    let reused_identity = super::leaf_identity::from_file(&replacement).unwrap();
    *target.leaf_identity.lock().unwrap() = Some(reused_identity);

    let rollback = target.write_direct(b"rollback");
    assert_eq!(std::fs::read(&target_path).unwrap(), b"UNRELATED_SENTINEL");
    assert!(
        rollback.is_err(),
        "a forced identity collision must not authorize the unrelated leaf"
    );

    AnchoredTarget::open(&target_path)
        .unwrap()
        .write_direct(b"legitimate rollback")
        .unwrap();
    assert_eq!(std::fs::read(&target_path).unwrap(), b"legitimate rollback");
}

#[test]
fn direct_create_is_exclusive_and_copy_rejects_hardlink_substitution() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("source");
    let missing = dir.path().join("missing");
    let outside_path = dir.path().join("outside-sentinel");
    std::fs::write(&source, b"copy-source").unwrap();
    std::fs::write(&outside_path, b"OUTSIDE_SENTINEL").unwrap();

    let new_target = AnchoredTarget::open(&missing).unwrap();
    new_target.write_direct(b"created").unwrap();
    assert_eq!(std::fs::read(&missing).unwrap(), b"created");

    let injected = dir.path().join("injected");
    let absent_anchor = AnchoredTarget::open(&injected).unwrap();
    std::fs::hard_link(&outside_path, &injected).unwrap();
    assert!(absent_anchor.write_direct(b"ATTACKER").is_err());
    assert_eq!(std::fs::read(&outside_path).unwrap(), b"OUTSIDE_SENTINEL");

    let copied = dir.path().join("copied");
    let copy_target = AnchoredTarget::open(&copied).unwrap();
    copy_target.copy_regular_file_from(&source).unwrap();
    assert_eq!(std::fs::read(&copied).unwrap(), b"copy-source");

    let existing = dir.path().join("existing-copy-target");
    std::fs::write(&existing, b"preserve-existing").unwrap();
    assert!(AnchoredTarget::open(&existing)
        .unwrap()
        .copy_regular_file_from(&source)
        .is_err());
    assert_eq!(std::fs::read(&existing).unwrap(), b"preserve-existing");

    let swapped = dir.path().join("swapped");
    std::fs::write(&swapped, b"inside").unwrap();
    let swapped_anchor = AnchoredTarget::open(&swapped).unwrap();
    std::fs::remove_file(&swapped).unwrap();
    std::fs::hard_link(&outside_path, &swapped).unwrap();
    assert!(swapped_anchor.copy_regular_file_from(&source).is_err());
    assert_eq!(std::fs::read(&outside_path).unwrap(), b"OUTSIDE_SENTINEL");

    let copy_injected = dir.path().join("copy-injected");
    let absent_copy_anchor = AnchoredTarget::open(&copy_injected).unwrap();
    std::fs::hard_link(&outside_path, &copy_injected).unwrap();
    assert!(absent_copy_anchor.copy_regular_file_from(&source).is_err());
    assert_eq!(std::fs::read(&outside_path).unwrap(), b"OUTSIDE_SENTINEL");
}

#[cfg(unix)]
#[test]
fn copy_destination_is_private_from_the_first_open() {
    use std::os::unix::fs::PermissionsExt;

    let dir = tempfile::tempdir().unwrap();
    let destination = dir.path().join("private-copy");
    let file = AnchoredTarget::open(&destination)
        .unwrap()
        .open_leaf_create_new()
        .unwrap();

    assert_eq!(file.metadata().unwrap().permissions().mode() & 0o777, 0o600);
}

struct GrowingReader {
    stage: u8,
}

impl Read for GrowingReader {
    fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
        let bytes: &[u8] = match self.stage {
            0 => b"1234",
            1 => b"5",
            _ => return Ok(0),
        };
        self.stage += 1;
        let size = bytes.len().min(buffer.len());
        buffer[..size].copy_from_slice(&bytes[..size]);
        Ok(size)
    }
}

#[test]
fn bounded_copy_refuses_growth_without_writing_past_the_limit() {
    let mut source = GrowingReader { stage: 0 };
    let mut destination = Vec::new();

    assert!(copy_with_limit(&mut source, &mut destination, 4).is_err());
    assert_eq!(destination, b"1234");

    let mut source = Cursor::new(b"1234");
    let mut destination = Vec::new();
    assert_eq!(
        copy_with_limit(&mut source, &mut destination, 4).unwrap(),
        4
    );
    assert_eq!(destination, b"1234");
}

#[test]
fn anchored_source_parent_swap_keeps_reads_inside_the_opened_directory() {
    use std::ffi::OsStr;
    use std::fs;

    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("root");
    let source = root.join("source");
    let moved = root.join("moved-source");
    let outside = dir.path().join("outside");
    fs::create_dir_all(&source).unwrap();
    fs::create_dir(&outside).unwrap();
    fs::write(source.join("payload"), b"inside-root").unwrap();
    fs::write(outside.join("payload"), b"OUTSIDE_SENTINEL").unwrap();
    let root_anchor = AnchoredDirectory::open(&root).unwrap();
    let source_anchor = root_anchor.open_child(OsStr::new("source")).unwrap();

    #[cfg(unix)]
    {
        fs::rename(&source, &moved).unwrap();
        std::os::unix::fs::symlink(&outside, &source).unwrap();
    }
    #[cfg(windows)]
    assert!(fs::rename(&source, &moved).is_err());

    let mut opened = source_anchor
        .open_regular_file(OsStr::new("payload"))
        .unwrap();
    let mut bytes = Vec::new();
    opened.read_to_end(&mut bytes).unwrap();
    assert_eq!(bytes, b"inside-root");
    assert_eq!(
        fs::read(outside.join("payload")).unwrap(),
        b"OUTSIDE_SENTINEL"
    );
}

#[test]
fn anchored_read_link_refuses_names_outside_the_retained_directory() {
    let dir = tempfile::tempdir().unwrap();
    let anchor = AnchoredDirectory::open(dir.path()).unwrap();

    for name in [
        Path::new(".."),
        Path::new("../outside-link"),
        Path::new("/outside-link"),
    ] {
        assert!(anchor.read_link(name.as_os_str()).is_err());
    }
}

#[cfg(windows)]
#[test]
fn new_checkpoint_directories_use_a_protected_owner_only_dacl() {
    use std::ffi::OsStr;

    let dir = tempfile::tempdir().unwrap();
    let root = AnchoredDirectory::open(dir.path()).unwrap();
    let child = root.create_child(OsStr::new("private-checkpoint")).unwrap();
    let handle = child.handles.last().unwrap();

    assert!(super::windows::has_protected_owner_rights_ace(handle, 0x001f_01ff, 0x03).unwrap());
}

#[cfg(windows)]
#[test]
fn opened_source_security_is_copied_with_owner_group_and_owner_rights_mask() {
    use std::ffi::OsStr;
    use std::fs::{self, OpenOptions};
    use std::os::windows::fs::OpenOptionsExt;

    const FILE_GENERIC_READ: u32 = 0x0012_0089;
    let dir = tempfile::tempdir().unwrap();
    let source_path = dir.path().join("source");
    let destination_path = dir.path().join("destination");
    fs::write(&source_path, b"source bytes").unwrap();
    let source_acl_handle = OpenOptions::new()
        .read(true)
        .write(true)
        .access_mode(
            super::windows::GENERIC_WRITE
                | super::windows::WRITE_DAC
                | super::windows::READ_CONTROL,
        )
        .open(&source_path)
        .unwrap();
    super::windows::set_file_dacl_for_test(&source_acl_handle, "D:P(A;;FR;;;OW)").unwrap();
    drop(source_acl_handle);

    let source_anchor = AnchoredDirectory::open(dir.path()).unwrap();
    let source = source_anchor
        .open_regular_file(OsStr::new("source"))
        .unwrap();
    let destination = AnchoredTarget::open(&destination_path).unwrap();
    destination
        .copy_opened_regular_file_from(source, 1024)
        .unwrap();

    let source_handle = fs::File::open(&source_path).unwrap();
    let destination_handle = fs::File::open(&destination_path).unwrap();
    let source_security = super::windows::file_security_signature_for_test(&source_handle).unwrap();
    let destination_security =
        super::windows::file_security_signature_for_test(&destination_handle).unwrap();
    assert_eq!(destination_security, source_security);
    let source_dacl = super::windows::dacl_signature(&source_handle).unwrap();
    let destination_dacl = super::windows::dacl_signature(&destination_handle).unwrap();
    assert_eq!(destination_dacl, source_dacl);
    assert!(
        super::windows::has_protected_owner_rights_ace(&source_handle, FILE_GENERIC_READ, 0)
            .unwrap()
    );
    assert!(super::windows::has_protected_owner_rights_ace(
        &destination_handle,
        FILE_GENERIC_READ,
        0
    )
    .unwrap());
}

#[cfg(windows)]
#[test]
fn atomic_security_preservation_survives_postpublication_failure_and_rollback() {
    use std::fs::{self, OpenOptions};
    use std::os::windows::fs::OpenOptionsExt;

    const FILE_GENERIC_READ: u32 = 0x0012_0089;
    let dir = tempfile::tempdir().unwrap();
    let target_path = dir.path().join("transactional-target");
    fs::write(&target_path, b"old bytes").unwrap();
    let security_handle = OpenOptions::new()
        .read(true)
        .write(true)
        .access_mode(
            super::windows::GENERIC_WRITE
                | super::windows::WRITE_DAC
                | super::windows::READ_CONTROL,
        )
        .open(&target_path)
        .unwrap();
    super::windows::set_file_dacl_for_test(&security_handle, "D:P(A;;FR;;;OW)").unwrap();
    let original_security =
        super::windows::file_security_signature_for_test(&security_handle).unwrap();
    drop(security_handle);

    let target = AnchoredTarget::open(&target_path).unwrap();
    target
        .publish_atomic_preserving_permissions(b"forward bytes")
        .unwrap();
    let forward_handle = fs::File::open(&target_path).unwrap();
    assert_eq!(
        super::windows::file_security_signature_for_test(&forward_handle).unwrap(),
        original_security
    );
    assert!(
        super::windows::has_protected_owner_rights_ace(&forward_handle, FILE_GENERIC_READ, 0)
            .unwrap()
    );
    drop(forward_handle);

    let failure = target
        .atomic_write_inner(
            b"published before injected failure",
            |_| Ok(()),
            true,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::ParentSync {
                    anyhow::bail!("injected post-publication failure");
                }
                Ok(())
            },
        )
        .expect_err("the injected post-publication failure must surface");
    assert!(failure.published);
    target
        .publish_atomic_preserving_permissions(b"old bytes")
        .unwrap();

    let restored_handle = fs::File::open(&target_path).unwrap();
    assert_eq!(fs::read(&target_path).unwrap(), b"old bytes");
    assert_eq!(
        super::windows::file_security_signature_for_test(&restored_handle).unwrap(),
        original_security
    );
    assert!(
        super::windows::has_protected_owner_rights_ace(&restored_handle, FILE_GENERIC_READ, 0)
            .unwrap()
    );
}

#[test]
fn atomic_rewrite_of_hardlink_replaces_only_selected_name() {
    let dir = tempfile::tempdir().unwrap();
    let selected = dir.path().join("selected");
    let outside_path = dir.path().join("outside-sentinel");
    std::fs::write(&outside_path, b"OUTSIDE_SENTINEL").unwrap();
    std::fs::hard_link(&outside_path, &selected).unwrap();

    AnchoredTarget::open(&selected)
        .unwrap()
        .write_atomic_with_hook(b"replacement", |_| Ok(()))
        .unwrap();

    assert_eq!(std::fs::read(&selected).unwrap(), b"replacement");
    assert_eq!(std::fs::read(&outside_path).unwrap(), b"OUTSIDE_SENTINEL");
}

#[test]
fn atomic_replace_refuses_regular_leaf_swapped_at_last_prepublication_hook() {
    let dir = tempfile::tempdir().unwrap();
    let target_path = dir.path().join("index.json");
    let original_path = dir.path().join("original.json");
    let original = br#"{"records":["original"]}"#;
    let successor = br#"{"records":["SUCCESSOR_SENTINEL"]}"#;
    std::fs::write(&target_path, original).unwrap();
    let target = AnchoredTarget::open(&target_path).unwrap();

    let failure = target
        .atomic_write_inner(
            br#"{"records":["replacement"]}"#,
            |_| Ok(()),
            false,
            false,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Replace {
                    std::fs::rename(&target_path, &original_path)?;
                    std::fs::write(&target_path, successor)?;
                }
                Ok(())
            },
        )
        .expect_err("a leaf swapped after the last hook must fail identity validation");

    assert!(!failure.published);
    assert!(format!("{:#}", failure.error).contains("changed target identity"));
    assert_eq!(std::fs::read(&original_path).unwrap(), original);
    assert_eq!(std::fs::read(&target_path).unwrap(), successor);
    assert!(std::fs::read_dir(dir.path()).unwrap().all(|entry| {
        !entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with(".tg_tmp_")
    }));
}

#[test]
fn atomic_create_does_not_replace_a_leaf_created_after_identity_validation() {
    let dir = tempfile::tempdir().unwrap();
    let target_path = dir.path().join("new-index.json");
    let successor = br#"{"owner":"SUCCESSOR_SENTINEL"}"#;
    let target = AnchoredTarget::open(&target_path).unwrap();

    let failure = target
        .atomic_write_inner(
            br#"{"owner":"ours"}"#,
            |_| Ok(()),
            false,
            false,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Validated {
                    std::fs::write(&target_path, successor)?;
                }
                Ok(())
            },
        )
        .expect_err("publication must not replace a leaf that appeared after validation");

    assert!(!failure.published);
    assert_eq!(std::fs::read(&target_path).unwrap(), successor);
    assert!(std::fs::read_dir(dir.path()).unwrap().all(|entry| {
        !entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with(".tg_tmp_")
    }));
}

#[test]
fn anchored_remove_preserves_a_regular_successor_swapped_after_identity_check() {
    let dir = tempfile::tempdir().unwrap();
    let target_path = dir.path().join(".tg_index.lock");
    #[cfg(windows)]
    let displaced_path = dir.path().join("displaced-lock");
    let successor = b"999999\nsuccessor-token\n";
    std::fs::write(&target_path, b"123456\nowned-token\n").unwrap();
    let target = AnchoredTarget::open(&target_path).unwrap();

    let result = target.remove_file_with_hook(|| {
        #[cfg(unix)]
        std::fs::write(&target_path, successor)?;
        #[cfg(windows)]
        {
            std::fs::rename(&target_path, &displaced_path)?;
            std::fs::write(&target_path, successor)?;
        }
        Ok(())
    });

    #[cfg(unix)]
    assert!(result.is_ok());
    #[cfg(windows)]
    assert!(result.is_err(), "the changed leaf identity must be refused");
    assert_eq!(std::fs::read(&target_path).unwrap(), successor);
    #[cfg(windows)]
    assert_eq!(
        std::fs::read(&displaced_path).unwrap(),
        b"123456\nowned-token\n"
    );
}

#[cfg(unix)]
#[test]
fn c16_f06_unix_anchored_directory_pops_parent_dir_via_handles() {
    use std::os::unix::fs::MetadataExt;
    let dir = tempfile::tempdir().unwrap();
    let a = dir.path().join("a");
    let b = dir.path().join("b");
    std::fs::create_dir(&a).unwrap();
    std::fs::create_dir(&b).unwrap();
    let anchored = AnchoredDirectory::open(&a.join("..").join("b")).unwrap();
    let expected = std::fs::metadata(&b).unwrap();
    let actual = {
        use std::os::unix::io::FromRawFd;
        let dup = unsafe { libc::dup(anchored.raw_fd()) };
        assert!(dup >= 0);
        let file = unsafe { std::fs::File::from_raw_fd(dup) };
        file.metadata().unwrap()
    };
    assert_eq!(actual.dev(), expected.dev());
    assert_eq!(actual.ino(), expected.ino());
}

#[cfg(any(unix, windows))]
fn only_temp_in(dir: &Path) -> std::path::PathBuf {
    let mut temps = std::fs::read_dir(dir)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.to_string_lossy().contains(".tg_tmp_"));
    let temp = temps
        .next()
        .expect("a temp file must exist mid-publication");
    assert!(temps.next().is_none());
    temp
}

/// Publishes over an owner-only (protected) and an inheriting target, both in a folder that grants
/// Everyone read, calling `inspect` with the temp right after creation and after the content write.
#[cfg(windows)]
fn inspect_preserving_temp(inspect: impl Fn(AtomicPublishStage, &Path, &Security)) {
    use std::os::windows::fs::OpenOptionsExt;
    // The share spelling takes the fallback rename, and its temp file is created over SMB.
    for (protected, share) in [(true, false), (false, false), (true, true), (false, true)] {
        let dir = tempfile::tempdir().unwrap();
        let granted = std::process::Command::new("icacls")
            .arg(dir.path())
            .args(["/grant", "*S-1-1-0:(OI)(CI)(R)"])
            .output()
            .unwrap();
        assert!(granted.status.success(), "icacls grant failed");
        let root = if share {
            let Some(shared) = share_of(dir.path()) else {
                continue;
            };
            shared
        } else {
            dir.path().to_path_buf()
        };
        let path = root.join("target");
        std::fs::write(&path, b"before").unwrap();
        if protected {
            let handle = std::fs::OpenOptions::new()
                .access_mode(super::windows::WRITE_DAC | super::windows::READ_CONTROL)
                .open(&path)
                .unwrap();
            super::windows::set_file_dacl_for_test(&handle, "D:P(A;;FA;;;OW)").unwrap();
        }
        let expected = security(&path);
        let mut stages = 0;
        AnchoredTarget::open(&path)
            .unwrap()
            .atomic_write_inner(
                b"after",
                |_| Ok(()),
                true,
                true,
                false,
                true,
                |stage| {
                    if matches!(
                        stage,
                        AtomicPublishStage::CreateTemp | AtomicPublishStage::Write
                    ) {
                        stages += 1;
                        inspect(stage, &only_temp_in(dir.path()), &expected);
                    }
                    Ok(())
                },
            )
            .unwrap();
        assert_eq!(stages, 2);
        assert_eq!(std::fs::read(&path).unwrap(), b"after");
        assert_eq!(security(&path), expected, "protected={protected}");
    }
}

#[cfg(windows)]
type Security = super::windows::SecuritySignatureTuple;

#[cfg(windows)]
fn security(path: &Path) -> Security {
    let handle = std::fs::File::open(path).unwrap();
    super::windows::file_security_signature_for_test(&handle).unwrap()
}

/// C20-D3-F10 (b): no second writer can hold a handle that outlives publication.
#[cfg(windows)]
#[test]
fn preserving_publication_temp_refuses_writers() {
    inspect_preserving_temp(|_, temp, _| {
        let writer = std::fs::OpenOptions::new().write(true).open(temp);
        // 32 is ERROR_SHARING_VIOLATION, 5 is ERROR_ACCESS_DENIED.
        let code = writer.err().and_then(|error| error.raw_os_error());
        assert!(matches!(code, Some(32 | 5)), "writer not refused: {code:?}");
    });
}

/// C20-D3-F10 (a): the temp is never broader than the target.
#[cfg(windows)]
#[test]
fn preserving_publication_temp_is_never_broader_than_the_target() {
    inspect_preserving_temp(|stage, temp, expected| {
        if stage == AtomicPublishStage::CreateTemp {
            // A read handle taken now would survive the later DACL change.
            let read = std::fs::File::open(temp);
            assert!(read.is_err(), "temp readable before the DACL is applied");
        } else {
            assert_eq!(&security(temp), expected);
        }
    });
}

#[cfg(unix)]
#[test]
fn preserving_publication_temp_is_owner_only_until_the_final_mode() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"before").unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
    let mode = |path: &Path| std::fs::metadata(path).unwrap().permissions().mode() & 0o7777;
    let mut seen = None;
    AnchoredTarget::open(&path)
        .unwrap()
        .atomic_write_inner(
            b"after",
            |_| Ok(()),
            true,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Write {
                    seen = Some(mode(&only_temp_in(dir.path())));
                }
                Ok(())
            },
        )
        .unwrap();
    assert_eq!(seen, Some(0o600));
    assert_eq!(mode(&path), 0o644);
}

/// A target that is missing while its security is copied must not publish the still-private temp.
#[cfg(any(unix, windows))]
#[test]
fn preserving_publication_refuses_a_target_missing_during_the_security_copy() {
    #[cfg(windows)]
    let snapshot = security;
    #[cfg(unix)]
    let snapshot = |path: &Path| {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(path).unwrap().permissions().mode()
    };
    // Windows copies the security right after creating the temp file, Unix after flushing it.
    #[cfg(windows)]
    let (gone, back) = (AtomicPublishStage::CreateTemp, AtomicPublishStage::Write);
    #[cfg(unix)]
    let (gone, back) = (AtomicPublishStage::Flush, AtomicPublishStage::Replace);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    let away = dir.path().join("away");
    std::fs::write(&path, b"before").unwrap();
    let expected = snapshot(&path);
    let result = AnchoredTarget::open(&path).unwrap().atomic_write_inner(
        b"after",
        |_| Ok(()),
        true,
        true,
        false,
        true,
        |stage| {
            if stage == gone {
                std::fs::rename(&path, &away)?;
            } else if stage == back {
                std::fs::rename(&away, &path)?;
            }
            Ok(())
        },
    );
    if away.exists() {
        std::fs::rename(&away, &path).unwrap();
    }
    let error = result.expect_err("a missing target must refuse publication");
    assert!(!error.published, "published: {error}");
    assert_eq!(std::fs::read(&path).unwrap(), b"before");
    assert_eq!(snapshot(&path), expected);
    let names: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(names, ["target"]);
}

/// `dir` through this machine's administrative share. Where it cannot be reached: skipped on a
/// developer's machine, a failure in CI.
#[cfg(windows)]
fn share_of(dir: &Path) -> Option<std::path::PathBuf> {
    let (drive, rest) = dir.to_str().unwrap().split_once(':').unwrap();
    let shared = std::path::PathBuf::from(format!(r"\\localhost\{drive}${rest}"));
    if std::fs::metadata(&shared).is_ok() {
        return Some(shared);
    }
    assert!(
        std::env::var_os("CI").is_none(),
        "the administrative share is required in CI"
    );
    eprintln!("SKIPPED share case: the administrative share is not reachable");
    None
}

/// A virus scanner holds a file for a moment; a share reports that as access denied.
#[cfg(windows)]
#[test]
fn preserving_publication_retries_a_target_briefly_held_open_on_a_share() {
    let dir = tempfile::tempdir().unwrap();
    let Some(shared) = share_of(dir.path()) else {
        return;
    };
    let path = shared.join("target");
    std::fs::write(&path, b"before").unwrap();
    // Released on the first retry, so no timing is involved.
    let mut held = None;
    AnchoredTarget::open(&path)
        .unwrap()
        .atomic_write_inner(
            b"after",
            |_| Ok(()),
            true,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Validated {
                    held = Some(std::fs::File::open(&path)?);
                } else if stage == AtomicPublishStage::Retry {
                    held.take();
                }
                Ok(())
            },
        )
        .unwrap();
    assert_eq!(std::fs::read(&path).unwrap(), b"after");
}

/// The target is exchanged while the rename is being retried: the new one is left alone.
#[cfg(windows)]
#[test]
fn a_target_swapped_between_retries_is_refused_on_a_share() {
    let dir = tempfile::tempdir().unwrap();
    let Some(shared) = share_of(dir.path()) else {
        return;
    };
    let path = shared.join("target");
    std::fs::write(&path, b"before").unwrap();
    let mut held = None;
    let error = AnchoredTarget::open(&path)
        .unwrap()
        .atomic_write_inner(
            b"after",
            |_| Ok(()),
            true,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Validated {
                    held = Some(std::fs::File::open(&path)?);
                } else if stage == AtomicPublishStage::Retry && held.is_some() {
                    std::fs::rename(&path, shared.join("moved"))?;
                    std::fs::write(&path, b"other")?;
                    held.take();
                }
                Ok(())
            },
        )
        .expect_err("the target changed");
    assert!(!error.published, "{error}");
    assert!(
        format!("{:#}", error.error).contains("changed target identity"),
        "{:#}",
        error.error
    );
    assert_eq!(std::fs::read(&path).unwrap(), b"other");
}

/// The rename happened but was reported as failed: the new file must not be cleaned up.
#[cfg(windows)]
#[test]
fn a_rename_that_happened_despite_an_error_is_reported_as_published() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"before").unwrap();
    let error = AnchoredTarget::open(&path)
        .unwrap()
        .atomic_write_inner(
            b"after",
            |_| Ok(()),
            true,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Renamed {
                    anyhow::bail!("the reply was lost");
                }
                Ok(())
            },
        )
        .expect_err("the hook fails the publication");
    assert!(error.published, "{error}");
    assert_eq!(std::fs::read(&path).unwrap(), b"after");
}

/// A server may report one identity for every file: that alone does not mean published.
#[cfg(windows)]
#[test]
fn a_matching_identity_is_not_published_while_the_temp_name_remains() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"before").unwrap();
    let error = AnchoredTarget::open(&path)
        .unwrap()
        .atomic_write_inner(
            b"after",
            |_| Ok(()),
            true,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Validated {
                    // The target and the temp file now share an identity; nothing was renamed.
                    std::fs::remove_file(&path)?;
                    std::fs::hard_link(only_temp_in(dir.path()), &path)?;
                    anyhow::bail!("the rename failed");
                }
                Ok(())
            },
        )
        .expect_err("the hook fails the publication");
    assert!(!error.published, "{error}");
}

#[cfg(windows)]
#[test]
fn the_leftover_temp_message_names_both_places() {
    let missing = std::io::Error::from(std::io::ErrorKind::NotFound);
    let message =
        super::windows::leftover_temp(Path::new("the-temp"), Path::new("the-target"), &missing);
    assert!(message.contains("the-temp"), "{message}");
    assert!(
        message.contains("may be there or already at the-target"),
        "{message}"
    );
}

/// Another process replaces the published file before `tg` records it. The record must come from
/// the handle held since the file was written, not from whatever holds the name now: a freed inode
/// can be given to the replacement.
#[cfg(unix)]
#[test]
fn a_file_swapped_in_after_the_rename_is_never_trusted() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"before").unwrap();
    let target = AnchoredTarget::open(&path).unwrap();
    target
        .atomic_write_inner(
            b"after",
            |_| Ok(()),
            false,
            true,
            false,
            true,
            |stage| {
                if stage == AtomicPublishStage::Renamed {
                    std::fs::remove_file(&path)?;
                    std::fs::write(&path, b"intruder")?;
                }
                Ok(())
            },
        )
        .expect("the file that was written is still the one on record");
    assert!(target.validate_leaf_matches_expected().is_err());
}

/// The fallback reopens the file by name, which must work for a mode its owner cannot read, as
/// the new file has after rewriting one that was readable only through group or other rights.
#[cfg(unix)]
#[test]
fn the_reopen_fallback_works_for_a_file_its_owner_cannot_read() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"before").unwrap();
    let target = AnchoredTarget::open(&path).unwrap();

    super::unix::LOSE_RENAMED_HANDLE.set(true);
    let unreadable = |temp: &Path| -> anyhow::Result<()> {
        std::fs::set_permissions(temp, std::fs::Permissions::from_mode(0o044))?;
        Ok(())
    };
    let result =
        target.atomic_write_inner(b"after", unreadable, false, false, false, true, |_| Ok(()));
    super::unix::LOSE_RENAMED_HANDLE.set(false);

    result.expect("the rewrite succeeded on disk, so it is reported as such");
    #[cfg(target_os = "linux")]
    target.validate_leaf_matches_expected().unwrap();
}

#[cfg(unix)]
#[test]
fn removal_works_when_the_handle_is_lost_after_the_rename() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"lock").unwrap();
    let target = AnchoredTarget::open(&path).unwrap();

    super::unix::LOSE_RENAMED_HANDLE.set(true);
    let result = target.remove_file();
    super::unix::LOSE_RENAMED_HANDLE.set(false);

    result.unwrap();
    assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 0);
}

/// `remove_file` where the mount has no no-replace rename, with `hook` run on the moved-aside file.
#[cfg(unix)]
fn remove_without_noreplace_rename(
    path: &Path,
    hook: impl FnOnce() -> std::io::Result<()>,
) -> std::io::Result<()> {
    let target = AnchoredTarget::open(path).unwrap();
    super::leaf_removal::NO_NOREPLACE_RENAME.set(true);
    let result = target.remove_file_with_hook(hook);
    super::leaf_removal::NO_NOREPLACE_RENAME.set(false);
    result
}

#[cfg(unix)]
fn names_in(dir: &Path) -> Vec<String> {
    let mut names: Vec<String> = std::fs::read_dir(dir)
        .unwrap()
        .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    names.sort();
    names
}

#[cfg(unix)]
#[test]
fn removal_uses_a_plain_rename_where_no_replace_is_unsupported() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"lock").unwrap();

    remove_without_noreplace_rename(&path, || Ok(())).unwrap();

    assert!(names_in(dir.path()).is_empty());
}

#[cfg(unix)]
#[test]
fn a_refused_removal_is_restored_where_no_replace_is_unsupported() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"lock").unwrap();

    remove_without_noreplace_rename(&path, || Err(std::io::Error::other("refused")))
        .expect_err("the hook refuses");

    assert_eq!(names_in(dir.path()), ["target"]);
    assert_eq!(std::fs::read(&path).unwrap(), b"lock");
}

#[cfg(unix)]
#[test]
fn a_restore_never_overwrites_a_successor_and_names_the_file_left_behind() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("target");
    std::fs::write(&path, b"lock").unwrap();

    let error = remove_without_noreplace_rename(&path, || {
        std::fs::write(&path, b"successor")?;
        Err(std::io::Error::other("refused"))
    })
    .expect_err("the hook refuses");

    assert_eq!(std::fs::read(&path).unwrap(), b"successor");
    let names = names_in(dir.path());
    assert_eq!(names.len(), 2, "{names:?}");
    assert!(error.to_string().contains(&names[0]), "{error} {names:?}");
    assert_eq!(std::fs::read(dir.path().join(&names[0])).unwrap(), b"lock");
}
