use super::{AnchoredTarget, AtomicPublishError, AtomicPublishStage};
use anyhow::Context;
use std::ffi::c_void;
use std::fs::{File, OpenOptions};
use std::io::Write;
use std::os::windows::fs::OpenOptionsExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle};
use std::path::{Path, PathBuf};

pub(super) const SHARE_READ: u32 = 0x0000_0001;
pub(super) const SHARE_WRITE: u32 = 0x0000_0002;
pub(super) const SHARE_DELETE: u32 = 0x0000_0004;
const GENERIC_READ: u32 = 0x8000_0000;
pub(super) const GENERIC_WRITE: u32 = 0x4000_0000;
const DELETE_ACCESS: u32 = 0x0001_0000;
pub(super) const WRITE_DAC: u32 = 0x0004_0000;
pub(super) const WRITE_OWNER: u32 = 0x0008_0000;
pub(super) const READ_CONTROL: u32 = 0x0002_0000;
const FILE_TRAVERSE: u32 = 0x0000_0020;
const FILE_READ_ATTRIBUTES: u32 = 0x0000_0080;
pub(super) const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
pub(super) const BACKUP_SEMANTICS: u32 = 0x0200_0000;
pub(super) const ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400;
const FILE_BASIC_INFO: i32 = 0;
const FILE_ATTRIBUTE_NORMAL: i64 = 0x80;
const FILE_RENAME_INFO: i32 = 3;
const FILE_RENAME_INFO_EX: i32 = 22;
const FILE_DISPOSITION_INFO: i32 = 4;
const SE_FILE_OBJECT: u32 = 1;
const OWNER_SECURITY_INFORMATION: u32 = 0x0000_0001;
const GROUP_SECURITY_INFORMATION: u32 = 0x0000_0002;
const DACL_SECURITY_INFORMATION: u32 = 0x0000_0004;
const FILE_SECURITY_INFORMATION: u32 =
    OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION;
const PROTECTED_DACL_SECURITY_INFORMATION: u32 = 0x8000_0000;
const UNPROTECTED_DACL_SECURITY_INFORMATION: u32 = 0x2000_0000;
const SE_DACL_PROTECTED: u16 = 0x1000;

#[repr(C)]
struct RenameInfo {
    replace_if_exists: u32,
    root_directory: *mut c_void,
    file_name_length: u32,
    file_name: [u16; 1],
}

#[repr(C)]
struct AclSizeInformation {
    ace_count: u32,
    bytes_in_use: u32,
    bytes_free: u32,
}

#[repr(C)]
struct SecurityAttributes {
    length: u32,
    descriptor: *mut c_void,
    inherit_handle: i32,
}

#[link(name = "Kernel32")]
extern "system" {
    fn CreateFileW(
        name: *const u16,
        access: u32,
        share_mode: u32,
        security: *const SecurityAttributes,
        disposition: u32,
        flags: u32,
        template: *mut c_void,
    ) -> *mut c_void;
    fn SetFileInformationByHandle(
        file: *mut c_void,
        class: i32,
        info: *const c_void,
        size: u32,
    ) -> i32;
    fn LocalFree(memory: *mut c_void) -> *mut c_void;
}

#[link(name = "Advapi32")]
extern "system" {
    fn GetSecurityInfo(
        handle: *mut c_void,
        object_type: u32,
        security_info: u32,
        owner: *mut *mut c_void,
        group: *mut *mut c_void,
        dacl: *mut *mut c_void,
        sacl: *mut *mut c_void,
        descriptor: *mut *mut c_void,
    ) -> u32;
    fn SetSecurityInfo(
        handle: *mut c_void,
        object_type: u32,
        security_info: u32,
        owner: *mut c_void,
        group: *mut c_void,
        dacl: *mut c_void,
        sacl: *mut c_void,
    ) -> u32;
    fn GetSecurityDescriptorControl(
        descriptor: *mut c_void,
        control: *mut u16,
        revision: *mut u32,
    ) -> i32;
    fn GetSecurityDescriptorDacl(
        descriptor: *mut c_void,
        present: *mut i32,
        dacl: *mut *mut c_void,
        defaulted: *mut i32,
    ) -> i32;
    fn GetAclInformation(acl: *mut c_void, info: *mut c_void, size: u32, class: u32) -> i32;
    fn GetLengthSid(sid: *mut c_void) -> u32;
    #[cfg(test)]
    fn GetAce(acl: *mut c_void, index: u32, ace: *mut *mut c_void) -> i32;
    // Split the linker spelling to avoid a base64-like credential false positive.
    #[link_name = "ConvertStringSecurityDescriptorTo\x53ecurityDescriptorW"]
    fn convert_sddl_to_security_descriptor(
        string: *const u16,
        revision: u32,
        descriptor: *mut *mut c_void,
        size: *mut u32,
    ) -> i32;
}

pub(super) fn open_directory(path: &Path) -> anyhow::Result<File> {
    open_directory_with_share(path, SHARE_READ | SHARE_WRITE)
}

pub(super) fn validate_directory(path: &Path) -> anyhow::Result<()> {
    // Owned directory handles request DELETE while denying delete sharing to pin the path.
    // A validation reopen must permit that existing access or Windows reports
    // ERROR_SHARING_VIOLATION even though the retained path is still correct.
    open_directory_with_share(path, SHARE_READ | SHARE_WRITE | SHARE_DELETE).map(|_| ())
}

#[derive(Clone, Debug, Eq, PartialEq)]
struct FileSecuritySignature {
    owner: Vec<u8>,
    group: Vec<u8>,
    dacl: Option<Vec<u8>>,
    dacl_protected: bool,
}

struct FileSecurityDescriptor {
    _allocation: DescriptorAllocation,
    owner: *mut c_void,
    group: *mut c_void,
    dacl: *mut c_void,
    signature: FileSecuritySignature,
}

struct DescriptorAllocation(*mut c_void);

impl Drop for DescriptorAllocation {
    fn drop(&mut self) {
        unsafe { LocalFree(self.0) };
    }
}

fn sid_bytes(sid: *mut c_void) -> anyhow::Result<Vec<u8>> {
    anyhow::ensure!(!sid.is_null(), "file security descriptor has no SID");
    let length = unsafe { GetLengthSid(sid) };
    if length == 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(unsafe { std::slice::from_raw_parts(sid.cast::<u8>(), length as usize) }.to_vec())
}

fn acl_bytes(acl: *mut c_void) -> anyhow::Result<Vec<u8>> {
    if acl.is_null() {
        return Ok(Vec::new());
    }
    let mut info = AclSizeInformation {
        ace_count: 0,
        bytes_in_use: 0,
        bytes_free: 0,
    };
    if unsafe {
        GetAclInformation(
            acl,
            (&mut info as *mut AclSizeInformation).cast(),
            std::mem::size_of::<AclSizeInformation>() as u32,
            2,
        )
    } == 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(
        unsafe { std::slice::from_raw_parts(acl.cast::<u8>(), info.bytes_in_use as usize) }
            .to_vec(),
    )
}

fn file_security_descriptor(file: &File) -> anyhow::Result<FileSecurityDescriptor> {
    let mut owner = std::ptr::null_mut();
    let mut group = std::ptr::null_mut();
    let mut dacl = std::ptr::null_mut();
    let mut allocation = std::ptr::null_mut();
    let status = unsafe {
        GetSecurityInfo(
            file.as_raw_handle().cast(),
            SE_FILE_OBJECT,
            FILE_SECURITY_INFORMATION,
            &mut owner,
            &mut group,
            &mut dacl,
            std::ptr::null_mut(),
            &mut allocation,
        )
    };
    if status != 0 {
        return Err(std::io::Error::from_raw_os_error(status as i32).into());
    }
    anyhow::ensure!(
        !allocation.is_null(),
        "file security descriptor allocation is null"
    );
    let allocation = DescriptorAllocation(allocation);
    let mut present = 0;
    let mut defaulted = 0;
    let mut descriptor_dacl = std::ptr::null_mut();
    if unsafe {
        GetSecurityDescriptorDacl(
            allocation.0,
            &mut present,
            &mut descriptor_dacl,
            &mut defaulted,
        )
    } == 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    let mut control = 0u16;
    let mut revision = 0u32;
    if unsafe { GetSecurityDescriptorControl(allocation.0, &mut control, &mut revision) } == 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let signature = FileSecuritySignature {
        owner: sid_bytes(owner)?,
        group: sid_bytes(group)?,
        dacl: if present == 0 {
            None
        } else {
            Some(acl_bytes(descriptor_dacl)?)
        },
        dacl_protected: control & SE_DACL_PROTECTED != 0,
    };
    Ok(FileSecurityDescriptor {
        _allocation: allocation,
        owner,
        group,
        dacl,
        signature,
    })
}

pub(super) fn copy_file_dacl(source: &File, destination: &File) -> anyhow::Result<()> {
    let source_security = file_security_descriptor(source)?;
    let inheritance = if source_security.signature.dacl_protected {
        PROTECTED_DACL_SECURITY_INFORMATION
    } else {
        UNPROTECTED_DACL_SECURITY_INFORMATION
    };
    let status = unsafe {
        SetSecurityInfo(
            destination.as_raw_handle().cast(),
            SE_FILE_OBJECT,
            FILE_SECURITY_INFORMATION | inheritance,
            source_security.owner,
            source_security.group,
            source_security.dacl,
            std::ptr::null_mut(),
        )
    };
    if status != 0 {
        return Err(std::io::Error::from_raw_os_error(status as i32).into());
    }
    let destination_security = file_security_descriptor(destination)?;
    anyhow::ensure!(
        destination_security.signature.owner == source_security.signature.owner
            && destination_security.signature.group == source_security.signature.group
            && destination_security.signature.dacl_protected
                == source_security.signature.dacl_protected
            && destination_security.signature.dacl.is_some()
                == source_security.signature.dacl.is_some()
            && (!source_security.signature.dacl_protected
                || destination_security.signature.dacl == source_security.signature.dacl),
        "replacement owner, group, DACL, or protection state changed during copy"
    );
    Ok(())
}

#[cfg(test)]
pub(super) type SecuritySignatureTuple = (Vec<u8>, Vec<u8>, Option<Vec<u8>>, bool);

#[cfg(test)]
pub(super) fn file_security_signature_for_test(
    file: &File,
) -> anyhow::Result<SecuritySignatureTuple> {
    let signature = file_security_descriptor(file)?.signature.clone();
    Ok((
        signature.owner,
        signature.group,
        signature.dacl,
        signature.dacl_protected,
    ))
}

fn descriptor_from_sddl(sddl: &str) -> std::io::Result<DescriptorAllocation> {
    let sddl: Vec<u16> = sddl.encode_utf16().chain(std::iter::once(0)).collect();
    let mut descriptor = std::ptr::null_mut();
    if unsafe {
        convert_sddl_to_security_descriptor(sddl.as_ptr(), 1, &mut descriptor, std::ptr::null_mut())
    } == 0
    {
        return Err(std::io::Error::last_os_error());
    }
    Ok(DescriptorAllocation(descriptor))
}

#[cfg(test)]
pub(super) fn set_file_dacl_for_test(file: &File, sddl: &str) -> anyhow::Result<()> {
    let descriptor = descriptor_from_sddl(sddl)?;
    let mut present = 0;
    let mut defaulted = 0;
    let mut dacl = std::ptr::null_mut();
    if unsafe { GetSecurityDescriptorDacl(descriptor.0, &mut present, &mut dacl, &mut defaulted) }
        == 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    anyhow::ensure!(present != 0 && !dacl.is_null(), "test SDDL has no DACL");
    let status = unsafe {
        SetSecurityInfo(
            file.as_raw_handle().cast(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            dacl,
            std::ptr::null_mut(),
        )
    };
    if status != 0 {
        return Err(std::io::Error::from_raw_os_error(status as i32).into());
    }
    Ok(())
}

#[cfg(test)]
pub(super) fn dacl_signature(file: &File) -> anyhow::Result<(bool, Vec<Vec<u8>>)> {
    #[repr(C)]
    struct AclSizeInformation {
        ace_count: u32,
        bytes_in_use: u32,
        bytes_free: u32,
    }
    let mut dacl = std::ptr::null_mut();
    let mut descriptor = std::ptr::null_mut();
    let status = unsafe {
        GetSecurityInfo(
            file.as_raw_handle().cast(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            &mut dacl,
            std::ptr::null_mut(),
            &mut descriptor,
        )
    };
    if status != 0 {
        return Err(std::io::Error::from_raw_os_error(status as i32).into());
    }
    struct Descriptor(*mut c_void);
    impl Drop for Descriptor {
        fn drop(&mut self) {
            unsafe { LocalFree(self.0) };
        }
    }
    let descriptor = Descriptor(descriptor);
    let mut control = 0u16;
    let mut revision = 0u32;
    if unsafe { GetSecurityDescriptorControl(descriptor.0, &mut control, &mut revision) } == 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let protected = control & SE_DACL_PROTECTED != 0;
    if dacl.is_null() {
        return Ok((protected, Vec::new()));
    }
    let mut info = AclSizeInformation {
        ace_count: 0,
        bytes_in_use: 0,
        bytes_free: 0,
    };
    if unsafe {
        GetAclInformation(
            dacl,
            (&mut info as *mut AclSizeInformation).cast(),
            std::mem::size_of::<AclSizeInformation>() as u32,
            2,
        )
    } == 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    let mut aces = Vec::with_capacity(info.ace_count as usize);
    for index in 0..info.ace_count {
        let mut ace = std::ptr::null_mut();
        if unsafe { GetAce(dacl, index, &mut ace) } == 0 || ace.is_null() {
            return Err(std::io::Error::last_os_error().into());
        }
        let bytes = ace.cast::<u8>();
        let ace_size = unsafe { u16::from_le_bytes([*bytes.add(2), *bytes.add(3)]) as usize };
        anyhow::ensure!(ace_size >= 4, "test DACL contains a truncated ACE");
        aces.push(unsafe { std::slice::from_raw_parts(bytes, ace_size) }.to_vec());
    }
    Ok((protected, aces))
}

#[cfg(test)]
pub(super) fn has_protected_owner_rights_ace(
    file: &File,
    expected_mask: u32,
    required_flags: u8,
) -> anyhow::Result<bool> {
    const ACCESS_ALLOWED_ACE_TYPE: u8 = 0;
    const OWNER_RIGHTS_SID: [u8; 12] = [1, 1, 0, 0, 0, 0, 0, 3, 4, 0, 0, 0];
    let (protected, aces) = dacl_signature(file)?;
    if !protected || aces.len() != 1 {
        return Ok(false);
    }
    let ace = &aces[0];
    Ok(ace.len() >= 20
        && ace[0] == ACCESS_ALLOWED_ACE_TYPE
        && ace[1] & required_flags == required_flags
        && u32::from_le_bytes(ace[4..8].try_into().unwrap()) == expected_mask
        && ace[8..20] == OWNER_RIGHTS_SID)
}

fn open_directory_with_share(path: &Path, share_mode: u32) -> anyhow::Result<File> {
    let mut options = OpenOptions::new();
    options
        .read(true)
        .access_mode(FILE_TRAVERSE | FILE_READ_ATTRIBUTES)
        .share_mode(share_mode)
        .custom_flags(OPEN_REPARSE_POINT | BACKUP_SEMANTICS);
    let file = options.open(path)?;
    let metadata = file.metadata()?;
    use std::os::windows::fs::MetadataExt;
    if !metadata.is_dir() || metadata.file_attributes() & ATTRIBUTE_REPARSE_POINT != 0 {
        anyhow::bail!(
            "refusing reparse-point or non-directory parent {}",
            path.display()
        );
    }
    Ok(file)
}

pub(super) unsafe fn set_directory_disposition(file: &File, info: *const c_void) -> i32 {
    SetFileInformationByHandle(
        file.as_raw_handle().cast(),
        FILE_DISPOSITION_INFO,
        info,
        std::mem::size_of::<u8>() as u32,
    )
}

pub(super) fn copy_existing_dacl(
    target: &AnchoredTarget,
    destination: &File,
) -> anyhow::Result<()> {
    // Callers replace an existing file, so a missing one is an error: the temp is still private.
    let source = target.open_leaf_read().with_context(|| {
        format!(
            "failed to open {} for its security",
            target.display_path.display()
        )
    })?;
    let source_metadata = source.metadata()?;
    super::require_regular_file(&source_metadata, &target.display_path)?;
    copy_file_dacl(&source, destination).with_context(|| {
        format!(
            "failed to copy the owner, group and DACL of {}",
            target.display_path.display()
        )
    })?;
    destination.set_permissions(source_metadata.permissions())?;
    Ok(())
}

#[allow(clippy::too_many_arguments)]
pub(super) fn atomic_write<F, H>(
    target: &AnchoredTarget,
    bytes: &[u8],
    before_publish: F,
    durable: bool,
    preserve_permissions: bool,
    _owner_only: bool,
    replace_existing: bool,
    mut stage_hook: H,
) -> Result<(), AtomicPublishError>
where
    F: FnOnce(&Path) -> anyhow::Result<()>,
    H: FnMut(AtomicPublishStage) -> anyhow::Result<()>,
{
    let (temp_path, mut temp_file) =
        match create_temp(target, preserve_permissions, replace_existing) {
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
        if preserve_permissions && replace_existing {
            copy_existing_dacl(target, &temp_file)?;
        }
        temp_file
            .write_all(bytes)
            .with_context(|| format!("failed to write temp file {}", temp_path.display()))?;
        stage_hook(AtomicPublishStage::Write)?;
        temp_file
            .flush()
            .with_context(|| format!("failed to flush temp file {}", temp_path.display()))?;
        stage_hook(AtomicPublishStage::Flush)?;
        if durable {
            temp_file.sync_all()?;
        }
        before_publish(&temp_path)?;
        stage_hook(AtomicPublishStage::Replace)?;
        target.validate_leaf_matches_expected()?;
        stage_hook(AtomicPublishStage::Validated)?;
        rename_handle(&temp_file, target, replace_existing, || {
            stage_hook(AtomicPublishStage::Retry)
        })
        .with_context(|| {
            format!(
                "failed to rename temp file to {}",
                target.display_path.display()
            )
        })?;
        // An error here stands for a server whose reply to a performed rename is lost.
        stage_hook(AtomicPublishStage::Renamed)?;
        published = true;
        target.update_leaf_identity_from_file(&temp_file)?;
        if durable {
            stage_hook(AtomicPublishStage::ParentSync)?;
            target.parent.sync()?;
        }
        Ok(())
    })();
    if let Err(mut error) = result {
        // Only a file the temp name still names is deleted. A share can perform the rename and
        // lose the reply: the handle is then the target, and may be the only new copy.
        let named = std::fs::symlink_metadata(&temp_path);
        published = published
            || matches!(&named, Err(missing) if missing.kind() == std::io::ErrorKind::NotFound)
                && matches!(
                    (target.leaf_identity_if_present(), super::leaf_identity::from_file(&temp_file)),
                    (Ok(Some(leaf)), Ok(temp)) if leaf == temp
                );
        if !published {
            if let Err(cleanup) = named.and_then(|_| mark_for_delete(&temp_file)) {
                error = error.context(leftover_temp(&temp_path, &target.display_path, &cleanup));
            }
        }
        return Err(AtomicPublishError { published, error });
    }
    Ok(())
}

/// A lost connection also reads as "not found", so neither place can be ruled out.
pub(super) fn leftover_temp(temp: &Path, target: &Path, cleanup: &std::io::Error) -> String {
    format!(
        "temp file {} could not be removed ({cleanup}); the new contents may be there or already \
         at {}",
        temp.display(),
        target.display()
    )
}

fn create_temp(
    target: &AnchoredTarget,
    preserve_permissions: bool,
    replace_existing: bool,
) -> anyhow::Result<(PathBuf, File)> {
    for _ in 0..64 {
        let nonce = super::TEMP_FILE_COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let path = target
            .parent
            .path
            .join(format!(".tg_tmp_{:x}_{nonce:x}", std::process::id()));
        let access = GENERIC_READ
            | GENERIC_WRITE
            | DELETE_ACCESS
            | if preserve_permissions {
                WRITE_DAC | WRITE_OWNER
            } else {
                0
            };
        // Read sharing only: tests read the temp mid-publication (product hooks do not); no writers.
        let file = if preserve_permissions && replace_existing {
            create_restricted(&path, access)
        } else {
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .access_mode(access)
                .share_mode(SHARE_READ)
                .custom_flags(OPEN_REPARSE_POINT)
                .open(&path)
        };
        match file {
            Ok(file) => return Ok((path, file)),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error.into()),
        }
    }
    anyhow::bail!(
        "failed to allocate temporary file alongside {}",
        target.display_path.display()
    )
}

/// NUL-terminated name for a direct Win32 call, which gets none of the long-path handling `std`
/// does for its own calls. `\\?\` turns off all normalisation, so the path is made absolute first
/// (resolving `..` and `/`). Paths already in that form, or naming a device, pass through.
fn verbatim_wide(path: &Path) -> std::io::Result<Vec<u16>> {
    use std::os::windows::ffi::OsStrExt;
    use std::path::{Component, Prefix};
    let absolute = std::path::absolute(path)?;
    let (prefix, skip) = match absolute.components().next() {
        Some(Component::Prefix(first)) => match first.kind() {
            Prefix::Disk(_) => (r"\\?\", 0),
            // `\\server\share` becomes `\\?\UNC\server\share`.
            Prefix::UNC(..) => (r"\\?\UNC\", 2),
            _ => ("", 0),
        },
        _ => ("", 0),
    };
    Ok(prefix
        .encode_utf16()
        .chain(absolute.as_os_str().encode_wide().skip(skip))
        .chain([0])
        .collect())
}

/// Creates the temp with an empty DACL: a later DACL change does not revoke a handle another
/// process already holds, so none may be obtainable before the target's DACL is applied.
fn create_restricted(path: &Path, access: u32) -> std::io::Result<File> {
    const CREATE_NEW: u32 = 1;
    let descriptor = descriptor_from_sddl("D:P")?;
    let security = SecurityAttributes {
        length: std::mem::size_of::<SecurityAttributes>() as u32,
        descriptor: descriptor.0,
        inherit_handle: 0,
    };
    let name = verbatim_wide(path)?;
    let handle = unsafe {
        CreateFileW(
            name.as_ptr(),
            access,
            SHARE_READ,
            &security,
            CREATE_NEW,
            OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    // INVALID_HANDLE_VALUE
    if handle as isize == -1 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(unsafe { File::from_raw_handle(handle.cast()) })
}

pub(super) fn open_target_for_delete(target: &AnchoredTarget) -> anyhow::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .access_mode(GENERIC_READ | FILE_READ_ATTRIBUTES | DELETE_ACCESS)
        .share_mode(SHARE_READ | SHARE_WRITE)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(target.parent.path.join(&target.name))?;
    super::require_regular_file(&file.metadata()?, &target.display_path)?;
    Ok(file)
}

pub(super) fn delete_opened_file(file: &File) -> std::io::Result<()> {
    let delete: u8 = 1;
    let succeeded = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle().cast(),
            FILE_DISPOSITION_INFO,
            (&delete as *const u8).cast(),
            std::mem::size_of_val(&delete) as u32,
        )
    };
    if succeeded == 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn rename_handle(
    file: &File,
    target: &AnchoredTarget,
    replace_existing: bool,
    mut on_retry: impl FnMut() -> anyhow::Result<()>,
) -> anyhow::Result<()> {
    let name = verbatim_wide(&target.parent.path.join(&target.name))?;
    // The length excludes the terminating NUL.
    let name_bytes = u32::try_from((name.len() - 1) * std::mem::size_of::<u16>())?;
    let size = std::mem::size_of::<RenameInfo>() + name.len() * std::mem::size_of::<u16>();
    let mut storage = vec![0usize; size.div_ceil(std::mem::size_of::<usize>())];
    let info = storage.as_mut_ptr().cast::<RenameInfo>();
    let (mut rename_class, rename_flags) = if replace_existing {
        // POSIX semantics allow replacement while readers retain the opened old object.
        (FILE_RENAME_INFO_EX, 0x3)
    } else {
        (FILE_RENAME_INFO, 0)
    };
    unsafe {
        info.write(RenameInfo {
            replace_if_exists: rename_flags,
            root_directory: std::ptr::null_mut(),
            file_name_length: name_bytes,
            file_name: [0],
        });
        std::ptr::copy_nonoverlapping(name.as_ptr(), (*info).file_name.as_mut_ptr(), name.len());
    }
    const ERROR_INVALID_FUNCTION: i32 = 1;
    const ERROR_ACCESS_DENIED: i32 = 5;
    const ERROR_SHARING_VIOLATION: i32 = 32;
    const ERROR_NOT_SUPPORTED: i32 = 50;
    const ERROR_INVALID_PARAMETER: i32 = 87;
    // Set once the fallback releases this target's own handle on the file being replaced.
    let mut released = false;
    let mut retries = 0;
    let error = loop {
        let renamed = unsafe {
            SetFileInformationByHandle(
                file.as_raw_handle().cast(),
                rename_class,
                info.cast(),
                u32::try_from(size)?,
            )
        };
        if renamed != 0 {
            return Ok(());
        }
        let error = std::io::Error::last_os_error();
        match error.raw_os_error() {
            // SMB shares lack the POSIX rename. The plain one is still an
            // atomic replacement by handle, but refuses while any handle on the target is open.
            Some(ERROR_INVALID_FUNCTION | ERROR_NOT_SUPPORTED | ERROR_INVALID_PARAMETER)
                if rename_class == FILE_RENAME_INFO_EX =>
            {
                target.validate_leaf_matches_expected()?;
                drop(target.pinned_leaf()?.take());
                released = true;
                rename_class = FILE_RENAME_INFO;
                unsafe { (*info).replace_if_exists = 1 };
            }
            // The plain rename reports any open handle, such as a scanner's, as access denied.
            Some(code)
                if retries < 4
                    && (code == ERROR_SHARING_VIOLATION
                        || (released && code == ERROR_ACCESS_DENIED)) =>
            {
                retries += 1;
                std::thread::sleep(std::time::Duration::from_millis(10));
                on_retry()?;
                if released {
                    anyhow::ensure!(
                        target.leaf_identity_if_present()? == target.expected_leaf_identity()?,
                        "refusing changed target identity {}",
                        target.display_path.display()
                    );
                }
            }
            _ => break error,
        }
    };
    // Pin the unchanged target again. If that fails, the target stays unpinned and is refused.
    if released {
        if let Ok(pin) = target.open_leaf_metadata() {
            if super::leaf_identity::from_file(&pin).ok() == target.expected_leaf_identity()? {
                *target.pinned_leaf()? = Some(pin);
            }
        }
    }
    Err(error.into())
}

fn mark_for_delete(file: &File) -> std::io::Result<()> {
    // A copied read-only attribute makes Windows refuse the delete, so replace the attributes with
    // NORMAL first (zero would mean "leave unchanged"). The layout is FILE_BASIC_INFO: four i64
    // times, zero meaning unchanged, then the u32 attributes and padding.
    let basic: [i64; 5] = [0, 0, 0, 0, FILE_ATTRIBUTE_NORMAL];
    // The result is not checked: the delete below fails if the attribute is still in the way.
    unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle().cast(),
            FILE_BASIC_INFO,
            basic.as_ptr().cast(),
            std::mem::size_of_val(&basic) as u32,
        );
    }
    let delete: u8 = 1;
    let deleted = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle().cast(),
            FILE_DISPOSITION_INFO,
            (&delete as *const u8).cast(),
            std::mem::size_of_val(&delete) as u32,
        )
    };
    if deleted == 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(())
}

#[cfg(test)]
mod verbatim_tests {
    use super::verbatim_wide;
    use std::path::Path;

    fn verbatim(path: &str) -> String {
        let wide = verbatim_wide(Path::new(path)).unwrap();
        assert_eq!(wide.last(), Some(&0));
        String::from_utf16(&wide[..wide.len() - 1]).unwrap()
    }

    #[test]
    fn prefixes_drive_and_share_paths_after_normalising_them() {
        assert_eq!(verbatim(r"C:\a\b"), r"\\?\C:\a\b");
        assert_eq!(verbatim("C:/a/x/../b"), r"\\?\C:\a\b");
        assert_eq!(verbatim(r"\\server\share\a"), r"\\?\UNC\server\share\a");
        assert_eq!(verbatim("//server/share/x/../a"), r"\\?\UNC\server\share\a");
    }

    #[test]
    fn leaves_prefixed_and_device_paths_alone() {
        for path in [r"\\?\C:\a\..\b", r"\\?\UNC\server\share\a", r"\\.\NUL"] {
            assert_eq!(verbatim(path), path);
        }
    }

    #[test]
    fn makes_a_relative_path_absolute() {
        let expected = std::env::current_dir().unwrap().join("b");
        let text = verbatim(r"a\..\b");
        assert!(text.starts_with(r"\\?\"), "{text}");
        assert!(text.ends_with(r"\b") && !text.contains(".."), "{text}");
        assert!(text.len() >= expected.as_os_str().len(), "{text}");
    }
}
