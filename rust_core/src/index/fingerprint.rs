use super::{
    file_paths_from_walk, index_walker, is_tg_index_owned_entry, metadata_mtime_ns,
    relativize_entry, FileTrigramHits, MAX_INDEXED_FILE_BYTES, TREE_FINGERPRINT_TOP_LEVEL_CAP,
    TRIGRAM_LEN,
};
use crate::native_search::binary::{bom_decoded, has_bom};
use anyhow::{Context, Result};
use memmap2::MmapOptions;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{self, Read as _};
use std::path::{Path, PathBuf};

pub(super) type SampledFileFingerprint = (PathBuf, u64, u128, [u8; 32]);

pub(super) struct ExtractedFile {
    pub(super) hits: FileTrigramHits,
    pub(super) content_digest: [u8; 32],
    pub(super) size: u64,
    pub(super) mtime_ns: u128,
}

pub(super) fn hash_file_stream(file: &mut File, path: &Path) -> Result<([u8; 32], u64)> {
    let mut file_hasher = Sha256::new();
    let mut chunk = [0u8; 64 * 1024];
    let mut total_bytes = 0u64;
    loop {
        match file.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                total_bytes += n as u64;
                file_hasher.update(&chunk[..n]);
            }
            Err(error) => {
                return Err(error).with_context(|| {
                    format!("failed to read fingerprint file {}", path.display())
                });
            }
        }
    }
    Ok((file_hasher.finalize().into(), total_bytes))
}

pub(crate) fn hash_single_file(path: &Path) -> Result<[u8; 32]> {
    let mut file = File::open(path)
        .with_context(|| format!("failed to open fingerprint file {}", path.display()))?;
    let (digest, _) = hash_file_stream(&mut file, path)?;
    Ok(digest)
}

pub(super) fn is_top_level_sampled_rel_path(rel_path: &Path, root_is_file: bool) -> bool {
    if root_is_file {
        return rel_path.as_os_str().is_empty();
    }
    !rel_path.as_os_str().is_empty()
        && rel_path.parent() == Some(Path::new(""))
        && !rel_path.file_name().is_some_and(is_tg_index_owned_entry)
}

pub(super) fn aggregate_tree_fingerprint(
    sampled: &mut [SampledFileFingerprint],
) -> ([u8; 32], HashMap<PathBuf, [u8; 32]>) {
    sampled.sort_by(|a, b| a.0.cmp(&b.0));
    let mut hasher = Sha256::new();
    let mut sampled_hashes = HashMap::new();
    for (rel_path, size, mtime_ns, content_digest) in
        sampled.iter().take(TREE_FINGERPRINT_TOP_LEVEL_CAP)
    {
        if let Some(name) = rel_path.file_name() {
            hasher.update(name.to_string_lossy().as_bytes());
        }
        hasher.update(size.to_le_bytes());
        hasher.update(mtime_ns.to_le_bytes());
        hasher.update(content_digest);
        sampled_hashes.insert(rel_path.clone(), *content_digest);
    }
    let digest: [u8; 32] = hasher.finalize().into();
    (digest, sampled_hashes)
}

pub(super) fn compute_tree_fingerprint_entries(
    canonical_root: &Path,
    no_ignore: bool,
) -> Result<Vec<SampledFileFingerprint>> {
    if canonical_root.is_file() {
        let mut file = File::open(canonical_root).with_context(|| {
            format!(
                "failed to open fingerprint file {}",
                canonical_root.display()
            )
        })?;
        let meta = file.metadata().with_context(|| {
            format!(
                "failed to read fingerprint metadata for {}",
                canonical_root.display()
            )
        })?;
        if !meta.is_file() {
            anyhow::bail!(
                "fingerprinted entry changed type: {}",
                canonical_root.display()
            );
        }
        let mtime_ns = metadata_mtime_ns(&meta, canonical_root)?;
        let (content_digest, size) = hash_file_stream(&mut file, canonical_root)?;
        return Ok(vec![(PathBuf::new(), size, mtime_ns, content_digest)]);
    }

    let mut builder = index_walker(canonical_root, no_ignore);
    builder.max_depth(Some(1));
    let mut names: Vec<PathBuf> = file_paths_from_walk(canonical_root, builder.build())?
        .into_iter()
        .filter(|path| path.parent() == Some(canonical_root))
        .collect();
    names.sort();
    let mut sampled = Vec::new();
    for entry in names
        .into_iter()
        .filter(|path| !path.file_name().is_some_and(is_tg_index_owned_entry))
        .take(TREE_FINGERPRINT_TOP_LEVEL_CAP)
    {
        let mut file = File::open(&entry)
            .with_context(|| format!("failed to open fingerprint file {}", entry.display()))?;
        let meta = file.metadata().with_context(|| {
            format!(
                "failed to read fingerprint metadata for {}",
                entry.display()
            )
        })?;
        if !meta.is_file() {
            anyhow::bail!("fingerprinted entry changed type: {}", entry.display());
        }
        let mtime_ns = metadata_mtime_ns(&meta, &entry)?;
        // Content hashing detects sampled edits that preserve size and mtime.
        let (content_digest, size) = hash_file_stream(&mut file, &entry)?;
        let rel_path = relativize_entry(&entry, canonical_root)?;
        sampled.push((rel_path, size, mtime_ns, content_digest));
    }
    Ok(sampled)
}

pub(crate) fn compute_tree_fingerprint(canonical_root: &Path, no_ignore: bool) -> Result<[u8; 32]> {
    let mut sampled = compute_tree_fingerprint_entries(canonical_root, no_ignore)?;
    Ok(aggregate_tree_fingerprint(&mut sampled).0)
}

fn extract_trigrams_from_bytes(bytes: &[u8]) -> FileTrigramHits {
    // Postings and their line numbers come from the text `collect_matches` reads.
    let mut decoded = Vec::new();
    let bytes = if has_bom(bytes) {
        bom_decoded(bytes)
            .read_to_end(&mut decoded)
            .expect("decoding bytes in memory cannot fail");
        &decoded[..]
    } else {
        bytes
    };
    let mut trigrams = Vec::new();
    let mut seen = HashSet::new();
    for (line_num, line) in (1_u32..).zip(bytes.split(|&b| b == b'\n')) {
        // Reuse a small set; clearing one that a long line made large costs its whole size.
        if seen.capacity() > 1024 {
            seen = HashSet::new();
        }
        seen.clear();
        for window in line.windows(TRIGRAM_LEN) {
            let tri = [window[0], window[1], window[2]].map(|b| b.to_ascii_lowercase());
            if seen.insert(tri) {
                trigrams.push((tri, line_num));
            }
        }
    }
    trigrams
}

fn extract_from_stream(file: &mut File, path: &Path, mtime_ns: u128) -> Result<ExtractedFile> {
    let mut hasher = Sha256::new();
    let mut buffered: Option<Vec<u8>> = Some(Vec::new());
    let mut total_bytes = 0u64;
    let mut chunk = [0u8; 64 * 1024];
    loop {
        match file.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                let slice = &chunk[..n];
                hasher.update(slice);
                total_bytes += n as u64;
                if let Some(buf) = buffered.as_mut() {
                    if total_bytes <= MAX_INDEXED_FILE_BYTES {
                        buf.extend_from_slice(slice);
                    } else {
                        buffered = None;
                    }
                }
            }
            Err(error) => {
                return Err(error)
                    .with_context(|| format!("failed to read index file {}", path.display()));
            }
        }
    }
    let content_digest: [u8; 32] = hasher.finalize().into();
    let hits = match buffered {
        Some(buf) => extract_trigrams_from_bytes(&buf),
        None => Vec::new(),
    };
    Ok(ExtractedFile {
        hits,
        content_digest,
        size: total_bytes,
        mtime_ns,
    })
}

pub(super) fn extract_file_trigrams(path: &Path) -> Result<ExtractedFile> {
    extract_file_trigrams_with(
        path,
        |file| file.metadata(),
        |file| unsafe { MmapOptions::new().map(file) },
    )
}

pub(super) fn extract_file_trigrams_with(
    path: &Path,
    metadata: impl FnOnce(&File) -> io::Result<fs::Metadata>,
    map: impl FnOnce(&File) -> io::Result<memmap2::Mmap>,
) -> Result<ExtractedFile> {
    let mut file = File::open(path)
        .with_context(|| format!("failed to open index file {}", path.display()))?;
    let meta = metadata(&file)
        .with_context(|| format!("failed to read index file metadata for {}", path.display()))?;
    let mtime_ns = metadata_mtime_ns(&meta, path)?;
    if meta.len() == 0 || meta.len() > MAX_INDEXED_FILE_BYTES {
        return extract_from_stream(&mut file, path, mtime_ns);
    }

    let mmap =
        map(&file).with_context(|| format!("failed to map index file {}", path.display()))?;
    if mmap.len() as u64 > MAX_INDEXED_FILE_BYTES {
        drop(mmap);
        return extract_from_stream(&mut file, path, mtime_ns);
    }
    // Copy the bounded (<= 10 MiB) mapping into an immutable private buffer once so the
    // SHA-256 digest and trigram postings are always derived from the exact same bytes.
    let snapshot = mmap.to_vec();
    drop(mmap);
    let content_digest: [u8; 32] = Sha256::digest(&snapshot).into();
    let size = snapshot.len() as u64;
    let hits = extract_trigrams_from_bytes(&snapshot);

    Ok(ExtractedFile {
        hits,
        content_digest,
        size,
        mtime_ns,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_line_lists_its_lowercase_trigrams_once_in_order() {
        let hits = extract_trigrams_from_bytes(b"baBAba\n\nxy\nABa\xff\n");

        let expected: FileTrigramHits = vec![
            (*b"bab", 1),
            (*b"aba", 1),
            (*b"aba", 4),
            ([b'b', b'a', 0xff], 4),
        ];
        assert_eq!(hits, expected);
    }
}
