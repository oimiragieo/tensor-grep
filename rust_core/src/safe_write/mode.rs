//! Unix mode of a file that replaces another one. The calculation is plain integer logic so it is
//! tested on every platform.

/// The source's mode, without setuid/setgid when the replacement's owner or group differs:
/// those bits must not move to another identity. Owners are `(uid, gid)`.
pub(super) fn replacement_mode(
    source_mode: u32,
    source_owner: (u32, u32),
    replacement_owner: (u32, u32),
) -> u32 {
    if source_owner == replacement_owner {
        source_mode
    } else {
        source_mode & !0o6000
    }
}

/// Applies the source's mode to the replacement, using the two already open files only.
#[cfg(unix)]
pub(super) fn copy_mode(
    source: &std::fs::Metadata,
    destination: &std::fs::File,
) -> std::io::Result<()> {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    let replacement = destination.metadata()?;
    let mode = replacement_mode(
        source.mode(),
        (source.uid(), source.gid()),
        (replacement.uid(), replacement.gid()),
    );
    destination.set_permissions(std::fs::Permissions::from_mode(mode))
}

#[cfg(test)]
mod tests {
    use super::replacement_mode;

    #[test]
    fn same_owner_and_group_keeps_setuid_and_setgid() {
        assert_eq!(replacement_mode(0o106755, (1, 2), (1, 2)), 0o106755);
    }

    #[test]
    fn different_owner_clears_setuid_and_setgid() {
        assert_eq!(replacement_mode(0o106755, (1, 2), (9, 2)), 0o100755);
    }

    #[test]
    fn different_group_clears_setuid_and_setgid() {
        assert_eq!(replacement_mode(0o106755, (1, 2), (1, 9)), 0o100755);
    }
}
