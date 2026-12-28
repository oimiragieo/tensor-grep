use super::{AnchoredTarget, AtomicPublishError, AtomicPublishStage};
use anyhow::Context;
use std::ffi::CString;
use std::io::Write;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

#[cfg(test)]
thread_local! {
    /// Takes the fallback on a file system that does not need it.
    pub(super) static LOSE_RENAMED_HANDLE: std::cell::Cell<bool> =
        const { std::cell::Cell::new(false) };
}

pub(super) fn lost_after_rename(renamed: &std::fs::File) -> bool {
    #[cfg(test)]
    if LOSE_RENAMED_HANDLE.get() {
        return true;
    }
    matches!(renamed.metadata(), Err(error) if error.kind() == std::io::ErrorKind::NotFound)
}

#[allow(clippy::too_many_arguments)]
pub(super) fn atomic_write<F, H>(
    target: &AnchoredTarget,
    bytes: &[u8],
    before_publish: F,
    durable: bool,
    preserve_permissions: bool,
    owner_only: bool,
    replace_existing: bool,
    mut stage_hook: H,
) -> Result<(), AtomicPublishError>
where
    F: FnOnce(&Path) -> anyhow::Result<()>,
    H: FnMut(AtomicPublishStage) -> anyhow::Result<()>,
{
    let parent_fd = target.parent.raw_fd();
    let owner_only = owner_only || (preserve_permissions && replace_existing);
    let (temp_name, temp_path, mut temp_file) = match create_temp(target, owner_only) {
        Ok(temp) => temp,
        Err(error) => {
            return Err(AtomicPublishError {
                published: false,
                error: error.context(format!(
                    "failed to create temp file alongside {}",
                    target.display_path.display()
                )),
            })
        }
    };
    let mut published = false;
    let result = (|| -> anyhow::Result<()> {
        stage_hook(AtomicPublishStage::CreateTemp)?;
        temp_file
            .write_all(bytes)
            .with_context(|| format!("failed to write temp file {}", temp_path.display()))?;
        stage_hook(AtomicPublishStage::Write)?;
        temp_file
            .flush()
            .with_context(|| format!("failed to flush temp file {}", temp_path.display()))?;
        stage_hook(AtomicPublishStage::Flush)?;
        if preserve_permissions && replace_existing {
            target.copy_existing_permissions_to(&temp_file)?;
        }
        if durable {
            temp_file.sync_all()?;
        }
        before_publish(&temp_path)?;
        stage_hook(AtomicPublishStage::Replace)?;
        target.validate_leaf_matches_expected()?;
        stage_hook(AtomicPublishStage::Validated)?;
        // Read before the rename: see the reopen below.
        let identity = super::leaf_identity::from_file(&temp_file)?;
        let name = CString::new(target.name.as_os_str().as_bytes())?;
        let temp = CString::new(temp_name.as_os_str().as_bytes())?;
        if replace_existing {
            if unsafe { libc::renameat(parent_fd, temp.as_ptr(), parent_fd, name.as_ptr()) } != 0 {
                return Err(std::io::Error::last_os_error()).with_context(|| {
                    format!(
                        "failed to rename temp file {} to {}",
                        temp_path.display(),
                        target.display_path.display()
                    )
                });
            }
            published = true;
        } else {
            // A same-directory hard link is an atomic no-replace publication. If the name
            // already exists, linkat fails without changing it; unsupported hard links fail
            // closed instead of falling back to replacement.
            if unsafe { libc::linkat(parent_fd, temp.as_ptr(), parent_fd, name.as_ptr(), 0) } != 0 {
                return Err(std::io::Error::last_os_error()).with_context(|| {
                    format!(
                        "failed to publish new file {} without replacing an existing leaf",
                        target.display_path.display()
                    )
                });
            }
            published = true;
            if unsafe { libc::unlinkat(parent_fd, temp.as_ptr(), 0) } != 0 {
                return Err(std::io::Error::last_os_error()).with_context(|| {
                    format!(
                        "published {} but could not unlink its temporary name",
                        target.display_path.display()
                    )
                });
            }
        }
        stage_hook(AtomicPublishStage::Renamed)?;
        // The handle stays open so that its inode cannot be given to another file. Where it can
        // no longer be read after the rename (a WSL `/mnt/<drive>` mount), it has to be closed
        // and the file pinned again by its new name.
        if lost_after_rename(&temp_file) {
            drop(temp_file);
            let (found, pinned) = target.pin_leaf()?;
            anyhow::ensure!(
                found == Some(identity),
                "refusing changed target identity {}",
                target.display_path.display()
            );
            *target
                .leaf_identity
                .lock()
                .map_err(|_| anyhow::anyhow!("target identity lock poisoned"))? = found;
            *target
                .pinned_leaf
                .lock()
                .map_err(|_| anyhow::anyhow!("target file handle lock poisoned"))? = pinned;
        } else {
            target.update_leaf_identity_from_file(&temp_file)?;
        }
        if durable {
            stage_hook(AtomicPublishStage::ParentSync)?;
            target.parent.sync()?;
        }
        Ok(())
    })();
    if let Err(mut error) = result {
        if !published {
            let temp = CString::new(temp_name.as_os_str().as_bytes()).unwrap();
            if unsafe { libc::unlinkat(parent_fd, temp.as_ptr(), 0) } != 0 {
                let cleanup = std::io::Error::last_os_error();
                let path = temp_path.display();
                error = error.context(format!("could not remove temp file {path} ({cleanup})"));
            }
        }
        return Err(AtomicPublishError { published, error });
    }
    Ok(())
}

fn create_temp(
    target: &AnchoredTarget,
    owner_only: bool,
) -> anyhow::Result<(std::ffi::OsString, std::path::PathBuf, std::fs::File)> {
    use std::os::unix::io::FromRawFd;
    for _ in 0..64 {
        let nonce = super::TEMP_FILE_COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let name: std::ffi::OsString = format!(".tg_tmp_{:x}_{nonce:x}", std::process::id()).into();
        let c_name = CString::new(name.as_os_str().as_bytes()).unwrap();
        let fd = unsafe {
            libc::openat(
                target.parent.raw_fd(),
                c_name.as_ptr(),
                libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_CLOEXEC | libc::O_NOFOLLOW,
                if owner_only { 0o600 } else { 0o666 },
            )
        };
        if fd >= 0 {
            let path = target.parent.path.join(&name);
            return Ok((name, path, unsafe { std::fs::File::from_raw_fd(fd) }));
        }
        let error = std::io::Error::last_os_error();
        if error.kind() != std::io::ErrorKind::AlreadyExists {
            return Err(error.into());
        }
    }
    anyhow::bail!(
        "failed to allocate temporary file alongside {}",
        target.display_path.display()
    )
}
