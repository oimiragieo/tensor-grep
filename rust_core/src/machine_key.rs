use crate::safe_write::AnchoredDirectory;
use anyhow::{Context, Result};
use sha2::{Digest, Sha256};
use std::ffi::OsStr;
use std::io::{ErrorKind, Read};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

const MACHINE_SECRET_FILE: &str = "machine_mac_v1.key";
const MACHINE_SECRET_LEN: usize = 32;

static MACHINE_SECRET_CACHE: Mutex<Option<[u8; MACHINE_SECRET_LEN]>> = Mutex::new(None);

pub fn random_bytes<const N: usize>() -> Result<[u8; N]> {
    let mut buf = [0u8; N];
    getrandom::fill(&mut buf).context("OS CSPRNG failed")?;
    Ok(buf)
}

#[cfg(windows)]
fn os_account_state_root() -> Result<PathBuf> {
    use std::ffi::OsString;
    use std::os::windows::ffi::OsStringExt;
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use std::ptr;
    use windows_sys::Win32::Security::{TOKEN_IMPERSONATE, TOKEN_QUERY};
    use windows_sys::Win32::System::Com::CoTaskMemFree;
    use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
    use windows_sys::Win32::UI::Shell::{FOLDERID_LocalAppData, SHGetKnownFolderPath};

    // Without the user's token Windows expands USERPROFILE from this process's environment.
    let mut raw_token = ptr::null_mut();
    let access = TOKEN_QUERY | TOKEN_IMPERSONATE;
    if unsafe { OpenProcessToken(GetCurrentProcess(), access, &mut raw_token) } == 0 {
        return Err(std::io::Error::last_os_error()).context("OpenProcessToken failed");
    }
    let token = unsafe { OwnedHandle::from_raw_handle(raw_token) };

    let mut raw_path = ptr::null_mut();
    let result = unsafe {
        SHGetKnownFolderPath(
            &FOLDERID_LocalAppData,
            0,
            token.as_raw_handle(),
            &mut raw_path,
        )
    };
    if result < 0 || raw_path.is_null() {
        unsafe { CoTaskMemFree(raw_path.cast()) };
        anyhow::bail!("SHGetKnownFolderPath(FOLDERID_LocalAppData) failed: {result:#x}");
    }

    let mut len = 0usize;
    unsafe {
        while *raw_path.add(len) != 0 {
            len += 1;
        }
    }
    let path = PathBuf::from(OsString::from_wide(unsafe {
        std::slice::from_raw_parts(raw_path, len)
    }));
    unsafe { CoTaskMemFree(raw_path.cast()) };
    Ok(path)
}

#[cfg(unix)]
fn os_account_state_root() -> Result<PathBuf> {
    use std::ffi::{CStr, OsStr};
    use std::os::unix::ffi::OsStrExt;
    use std::ptr;

    let uid = unsafe { libc::geteuid() };
    let mut buf_len = 4096usize;
    loop {
        let mut pwd = unsafe { std::mem::zeroed::<libc::passwd>() };
        let mut buf = vec![0u8; buf_len];
        let mut result: *mut libc::passwd = ptr::null_mut();
        let rc = unsafe {
            libc::getpwuid_r(
                uid,
                &mut pwd,
                buf.as_mut_ptr().cast::<libc::c_char>(),
                buf.len(),
                &mut result,
            )
        };
        if rc == libc::ERANGE && buf_len < 1024 * 1024 {
            buf_len *= 2;
            continue;
        }
        if rc != 0 {
            anyhow::bail!("getpwuid_r failed for effective user: errno {rc}");
        }
        if result.is_null() {
            anyhow::bail!("getpwuid_r found no passwd entry for effective user");
        }
        let home_ptr = pwd.pw_dir;
        if home_ptr.is_null() {
            anyhow::bail!("effective user's passwd entry has no home directory");
        }
        let home = unsafe { CStr::from_ptr(home_ptr) }.to_bytes();
        if home.is_empty() {
            anyhow::bail!("effective user's passwd entry has an empty home directory");
        }
        return Ok(PathBuf::from(OsStr::from_bytes(home)));
    }
}

fn os_account_state_dir_path() -> Result<(PathBuf, PathBuf)> {
    let base = std::fs::canonicalize(os_account_state_root()?)?;
    #[cfg(windows)]
    let target = base.join("tensor-grep");
    #[cfg(unix)]
    let target = base.join(".local").join("state").join("tensor-grep");
    #[cfg(not(any(windows, unix)))]
    anyhow::bail!("OS account state directory is unsupported on this platform");
    #[cfg(any(windows, unix))]
    Ok((base, target))
}

fn ensure_state_dir_outside_repo(repo_root: &Path, state_dir_path: &Path) -> Result<()> {
    let canonical_repo_root = std::fs::canonicalize(repo_root)?;
    let canonical_state =
        std::fs::canonicalize(state_dir_path).unwrap_or_else(|_| state_dir_path.to_path_buf());
    if canonical_state.starts_with(&canonical_repo_root) {
        anyhow::bail!(
            "OS account state directory {} lies inside repository root {}",
            canonical_state.display(),
            canonical_repo_root.display()
        );
    }
    Ok(())
}

/// A missing folder is created for the user alone: no key is trusted below one others can write.
#[cfg(unix)]
fn open_or_create_private_child(
    parent: &AnchoredDirectory,
    name: &str,
) -> Result<AnchoredDirectory> {
    let name = OsStr::new(name);
    match parent.create_child(name) {
        Err(err)
            if err
                .downcast_ref::<std::io::Error>()
                .is_some_and(|e| e.kind() == ErrorKind::AlreadyExists) =>
        {
            parent.open_child(name)
        }
        created => created,
    }
}

pub fn open_os_account_state_dir(repo_root: Option<&Path>) -> Result<AnchoredDirectory> {
    let (base, target) = os_account_state_dir_path()?;
    if let Some(root) = repo_root {
        ensure_state_dir_outside_repo(root, &target)?;
    }
    #[cfg(windows)]
    {
        let dir =
            AnchoredDirectory::open(&base)?.open_or_create_child(OsStr::new("tensor-grep"))?;
        if let Some(root) = repo_root {
            ensure_state_dir_outside_repo(root, dir.path())?;
        }
        Ok(dir)
    }
    #[cfg(unix)]
    {
        let home_dir = AnchoredDirectory::open(&base)?;
        let local_dir = open_or_create_private_child(&home_dir, ".local")?;
        let state_dir = open_or_create_private_child(&local_dir, "state")?;
        let dir = open_or_create_private_child(&state_dir, "tensor-grep")?;
        if let Some(root) = repo_root {
            ensure_state_dir_outside_repo(root, dir.path())?;
        }
        Ok(dir)
    }
    #[cfg(not(any(windows, unix)))]
    {
        let _ = (base, target);
        anyhow::bail!("OS account state directory is unsupported on this platform")
    }
}

fn open_existing_os_account_state_dir(
    repo_root: Option<&Path>,
) -> Result<Option<AnchoredDirectory>> {
    let (base, target) = os_account_state_dir_path()?;
    if let Some(root) = repo_root {
        ensure_state_dir_outside_repo(root, &target)?;
    }
    #[cfg(windows)]
    {
        let base_dir = AnchoredDirectory::open(&base)?;
        match base_dir.open_child(OsStr::new("tensor-grep")) {
            Ok(dir) => {
                if let Some(root) = repo_root {
                    ensure_state_dir_outside_repo(root, dir.path())?;
                }
                Ok(Some(dir))
            }
            Err(err)
                if err
                    .downcast_ref::<std::io::Error>()
                    .is_some_and(|e| e.kind() == ErrorKind::NotFound) =>
            {
                Ok(None)
            }
            Err(err) => Err(err),
        }
    }
    #[cfg(unix)]
    {
        let home_dir = AnchoredDirectory::open(&base)?;
        let local_dir = match home_dir.open_child(OsStr::new(".local")) {
            Ok(d) => d,
            Err(err)
                if err
                    .downcast_ref::<std::io::Error>()
                    .is_some_and(|e| e.kind() == ErrorKind::NotFound) =>
            {
                return Ok(None)
            }
            Err(err) => return Err(err),
        };
        let state_dir = match local_dir.open_child(OsStr::new("state")) {
            Ok(d) => d,
            Err(err)
                if err
                    .downcast_ref::<std::io::Error>()
                    .is_some_and(|e| e.kind() == ErrorKind::NotFound) =>
            {
                return Ok(None)
            }
            Err(err) => return Err(err),
        };
        match state_dir.open_child(OsStr::new("tensor-grep")) {
            Ok(dir) => {
                if let Some(root) = repo_root {
                    ensure_state_dir_outside_repo(root, dir.path())?;
                }
                Ok(Some(dir))
            }
            Err(err)
                if err
                    .downcast_ref::<std::io::Error>()
                    .is_some_and(|e| e.kind() == ErrorKind::NotFound) =>
            {
                Ok(None)
            }
            Err(err) => Err(err),
        }
    }
    #[cfg(not(any(windows, unix)))]
    {
        let _ = (base, target);
        anyhow::bail!("OS account state directory is unsupported on this platform")
    }
}

fn read_machine_secret(dir: &AnchoredDirectory) -> Result<Option<[u8; MACHINE_SECRET_LEN]>> {
    let file = match dir.open_regular_file(OsStr::new(MACHINE_SECRET_FILE)) {
        Ok(file) => file,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(err.into()),
    };
    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let meta = file.metadata()?;
        let uid = unsafe { libc::geteuid() };
        if meta.uid() != uid {
            anyhow::bail!("machine secret file is not owned by current user");
        }
        let mode = meta.permissions().mode();
        if mode & 0o077 != 0 {
            // Do not trust a previously group/world-accessible key; force rotation to a fresh 0600 key.
            return Ok(None);
        }
    }
    let mut bytes = Vec::with_capacity(MACHINE_SECRET_LEN + 1);
    file.take((MACHINE_SECRET_LEN + 1) as u64)
        .read_to_end(&mut bytes)?;
    if bytes.len() != MACHINE_SECRET_LEN {
        anyhow::bail!("invalid machine secret length: {}", bytes.len());
    }
    let mut secret = [0u8; MACHINE_SECRET_LEN];
    secret.copy_from_slice(&bytes);
    Ok(Some(secret))
}

#[cfg(unix)]
fn with_rotation_lock<T>(dir: &AnchoredDirectory, f: impl FnOnce() -> Result<T>) -> Result<T> {
    use std::ffi::CString;
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    use std::os::unix::io::{AsRawFd, FromRawFd};

    let dir_fd = dir.raw_fd();
    let lock_name = CString::new(".machine_hmac.key.lock")?;
    let raw_fd = unsafe {
        libc::openat(
            dir_fd,
            lock_name.as_ptr(),
            libc::O_WRONLY | libc::O_CREAT | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
            0o600 as libc::c_uint,
        )
    };
    if raw_fd < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    // SAFETY: raw_fd was just opened exclusively by openat above.
    let lock_file = unsafe { std::fs::File::from_raw_fd(raw_fd) };
    let meta = lock_file.metadata()?;
    let uid = unsafe { libc::geteuid() };
    if !meta.is_file() || meta.uid() != uid {
        anyhow::bail!("anchored lock file has unexpected type or owner");
    }
    if meta.permissions().mode() & 0o7777 != 0o600 {
        lock_file.set_permissions(std::fs::Permissions::from_mode(0o600))?;
    }
    if unsafe { libc::flock(lock_file.as_raw_fd(), libc::LOCK_EX) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let result = f();
    let _ = unsafe { libc::flock(lock_file.as_raw_fd(), libc::LOCK_UN) };
    result
}

#[cfg(not(unix))]
fn with_rotation_lock<T>(_dir: &AnchoredDirectory, f: impl FnOnce() -> Result<T>) -> Result<T> {
    f()
}

fn load_or_create_from(dir: &AnchoredDirectory) -> Result<[u8; MACHINE_SECRET_LEN]> {
    if let Some(secret) = read_machine_secret(dir)? {
        return Ok(secret);
    }
    let fresh = random_bytes::<MACHINE_SECRET_LEN>()?;
    let target = dir.target(OsStr::new(MACHINE_SECRET_FILE))?;
    match target.publish_atomic_new_owner_only(&fresh) {
        Ok(()) => Ok(fresh),
        Err(err) => with_rotation_lock(dir, || {
            if let Some(existing) = read_machine_secret(dir)? {
                return Ok(existing);
            }
            // Existing file was permissive/untrusted (returned Ok(None)); serialize rotation under
            // an exclusive flock on the anchored directory fd so competing rotators never race.
            let fresh_target = dir.target(OsStr::new(MACHINE_SECRET_FILE))?;
            fresh_target
                .publish_atomic_owner_only(&fresh)
                .map_err(|replace_err| replace_err.error.context(err.error.to_string()))?;
            Ok(fresh)
        }),
    }
}

fn cached_secret() -> Option<[u8; MACHINE_SECRET_LEN]> {
    MACHINE_SECRET_CACHE.lock().ok().and_then(|guard| *guard)
}

fn store_cached_secret(secret: [u8; MACHINE_SECRET_LEN]) {
    if let Ok(mut guard) = MACHINE_SECRET_CACHE.lock() {
        *guard = Some(secret);
    }
}

fn derive_key(master_secret: &[u8; MACHINE_SECRET_LEN], domain: &[u8]) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update(domain);
    hasher.update(b"\0");
    hasher.update(master_secret);
    hasher.finalize().into()
}

pub fn load_or_create_machine_secret(repo_root: &Path) -> Result<[u8; MACHINE_SECRET_LEN]> {
    let (_, target) = os_account_state_dir_path()?;
    ensure_state_dir_outside_repo(repo_root, &target)?;
    if let Some(secret) = cached_secret() {
        return Ok(secret);
    }
    let dir = open_os_account_state_dir(Some(repo_root))?;
    let secret = load_or_create_from(&dir)?;
    store_cached_secret(secret);
    Ok(secret)
}

pub fn load_existing_machine_secret(
    repo_root: Option<&Path>,
) -> Result<Option<[u8; MACHINE_SECRET_LEN]>> {
    let (_, target) = os_account_state_dir_path()?;
    if let Some(root) = repo_root {
        ensure_state_dir_outside_repo(root, &target)?;
    }
    if let Some(secret) = cached_secret() {
        return Ok(Some(secret));
    }
    let Some(dir) = open_existing_os_account_state_dir(repo_root)? else {
        return Ok(None);
    };
    let Some(secret) = read_machine_secret(&dir)? else {
        return Ok(None);
    };
    store_cached_secret(secret);
    Ok(Some(secret))
}

pub fn derive_domain_mac_key(repo_root: &Path, domain: &[u8]) -> Option<[u8; 32]> {
    let master_secret = load_or_create_machine_secret(repo_root).ok()?;
    Some(derive_key(&master_secret, domain))
}

pub fn derive_existing_domain_mac_key(
    repo_root: Option<&Path>,
    domain: &[u8],
) -> Result<Option<[u8; 32]>> {
    let Some(master_secret) = load_existing_machine_secret(repo_root)? else {
        return Ok(None);
    };
    Ok(Some(derive_key(&master_secret, domain)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn random_bytes_produces_distinct_non_zero_keys() {
        let a = random_bytes::<32>().expect("OS CSPRNG should succeed");
        let b = random_bytes::<32>().expect("OS CSPRNG should succeed");
        assert_ne!(a, [0u8; 32]);
        assert_ne!(b, [0u8; 32]);
        assert_ne!(a, b);
    }

    #[cfg(windows)]
    #[test]
    fn a_changed_userprofile_does_not_move_the_key_folder() {
        const EXPECTED: &str = "TG_TEST_EXPECTED_ACCOUNT_ROOT";
        let root = os_account_state_root().expect("account folder should resolve");
        if let Some(expected) = std::env::var_os(EXPECTED) {
            assert_eq!(root.as_os_str(), expected);
            return;
        }
        // A fresh process: Windows remembers the first answer for the life of a process.
        let home = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(home.path().join("AppData").join("Local")).unwrap();
        let status = std::process::Command::new(std::env::current_exe().unwrap())
            .arg("a_changed_userprofile_does_not_move_the_key_folder")
            .env("USERPROFILE", home.path())
            .env(EXPECTED, &root)
            .status()
            .unwrap();
        assert!(status.success());
    }

    #[test]
    fn load_or_create_from_creates_key_in_fresh_empty_directory() {
        let dir = tempfile::tempdir().unwrap();
        let anchored = AnchoredDirectory::open(dir.path()).unwrap();
        let created = load_or_create_from(&anchored).expect("fresh directory must create key");
        assert_ne!(created, [0u8; 32]);
        let reloaded = load_or_create_from(&anchored).expect("existing key must reload");
        assert_eq!(created, reloaded);
    }

    #[cfg(unix)]
    #[test]
    fn new_state_folders_are_private_under_a_shared_umask() {
        use std::os::unix::fs::PermissionsExt;
        const CHILD: &str = "TG_TEST_PRIVATE_CHILD";
        if let Some(home) = std::env::var_os(CHILD) {
            unsafe { libc::umask(0o002) };
            let home = AnchoredDirectory::open(Path::new(&home)).unwrap();
            for _ in 0..2 {
                let local = open_or_create_private_child(&home, ".local").unwrap();
                open_or_create_private_child(&local, "state").unwrap();
            }
            return;
        }
        // The umask belongs to the whole process, so change it in a fresh one.
        let home = tempfile::tempdir().unwrap();
        let status = std::process::Command::new(std::env::current_exe().unwrap())
            .arg("new_state_folders_are_private_under_a_shared_umask")
            .env(CHILD, home.path())
            .status()
            .unwrap();
        assert!(status.success());
        for name in [".local", ".local/state"] {
            let mode = std::fs::metadata(home.path().join(name))
                .unwrap()
                .permissions()
                .mode();
            assert_eq!(mode & 0o777, 0o700, "{name}");
        }
    }

    #[test]
    fn state_dir_inside_repo_is_rejected_before_creation() {
        let (base, target) = os_account_state_dir_path().expect("state dir path should resolve");
        assert!(ensure_state_dir_outside_repo(&base, &target).is_err());
    }
}
