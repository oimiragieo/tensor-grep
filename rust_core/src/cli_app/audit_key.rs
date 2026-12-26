use super::sha256_hex;
use anyhow::Context;
use std::io::Read;
use std::path::Path;
use subtle::ConstantTimeEq;

pub(crate) fn read_bounded_regular_key(path: &Path, max_bytes: usize) -> anyhow::Result<Vec<u8>> {
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        options.share_mode(0x0000_0007).custom_flags(0x0020_0000);
    }
    let file = options
        .open(path)
        .with_context(|| format!("failed to open audit signing key {}", path.display()))?;
    let metadata = file
        .metadata()
        .with_context(|| format!("failed to inspect audit signing key {}", path.display()))?;
    #[cfg(windows)]
    let regular = {
        use std::os::windows::fs::MetadataExt;
        metadata.is_file() && metadata.file_attributes() & 0x0000_0400 == 0
    };
    #[cfg(not(windows))]
    let regular = metadata.is_file();
    if !regular {
        anyhow::bail!(
            "audit signing key is not a regular file: {}",
            path.display()
        );
    }
    if metadata.len() > max_bytes as u64 {
        anyhow::bail!(
            "audit signing key exceeds {max_bytes} byte limit: {}",
            path.display()
        );
    }
    let limit = max_bytes
        .checked_add(1)
        .ok_or_else(|| anyhow::anyhow!("audit signing key size limit is too large"))?;
    let mut key_bytes = Vec::with_capacity(metadata.len() as usize);
    file.take(limit as u64)
        .read_to_end(&mut key_bytes)
        .with_context(|| format!("failed to read audit signing key {}", path.display()))?;
    if key_bytes.is_empty() {
        anyhow::bail!("audit signing key is empty: {}", path.display());
    }
    if key_bytes.len() > max_bytes {
        anyhow::bail!(
            "audit signing key exceeds {max_bytes} byte limit: {}",
            path.display()
        );
    }
    Ok(key_bytes)
}

pub(crate) fn decode_hmac_sha256_hex(value: &str) -> Option<[u8; 32]> {
    fn nibble(byte: u8) -> Option<u8> {
        match byte {
            b'0'..=b'9' => Some(byte - b'0'),
            b'a'..=b'f' => Some(byte - b'a' + 10),
            _ => None,
        }
    }
    let encoded = value.as_bytes();
    if encoded.len() != 64 || !value.is_ascii() {
        return None;
    }
    let mut decoded = [0_u8; 32];
    for (index, pair) in encoded.chunks_exact(2).enumerate() {
        decoded[index] = (nibble(pair[0])? << 4) | nibble(pair[1])?;
    }
    Some(decoded)
}

fn digests_equal(left: &str, right: &str) -> bool {
    left.as_bytes().ct_eq(right.as_bytes()).into()
}

/// `(digest to link against, body_intact)` for the previous manifest, mirroring Python's
/// `_previous_manifest_link_bytes`. The stored digest is only a claim: `body_intact` is false
/// when it does not match the body. Without a stored digest the link is the raw-bytes hash.
pub(crate) fn previous_manifest_link_bytes(raw: &[u8]) -> (String, bool) {
    let raw_link = || (sha256_hex(raw), true);
    let Ok(serde_json::Value::Object(mut body)) = serde_json::from_slice(raw) else {
        return raw_link();
    };
    let Some(serde_json::Value::String(stored)) = body.remove("manifest_sha256") else {
        return raw_link();
    };
    if stored.is_empty() {
        return raw_link();
    }
    body.remove("signature");
    let intact = serde_json::to_vec_pretty(&body)
        .is_ok_and(|canonical| digests_equal(&stored, &sha256_hex(&canonical)));
    (stored, intact)
}

/// Why `previous_digest` does not chain to the manifest at `path`, from one read of it.
pub(crate) fn previous_manifest_chain_error(
    path: &Path,
    previous_digest: &str,
) -> anyhow::Result<Option<&'static str>> {
    let raw = std::fs::read(path)
        .with_context(|| format!("failed to read previous audit manifest {}", path.display()))?;
    let (link, intact) = previous_manifest_link_bytes(&raw);
    Ok(if !digests_equal(previous_digest, &link) {
        Some("Previous manifest digest does not match previous_manifest_sha256.")
    } else if !intact {
        Some("Previous manifest body does not match its own manifest_sha256 (tampered or corrupt).")
    } else {
        None
    })
}
