//! SWHForest-style (arXiv:2611.11439) 64-bit AST structural summary bitset index.
//!
//! Stores per-file `(mtime_ns, change_time_ns, size, 64-bit AST node-kind/bigram signature bitset)`
//! in `<repo_root>/.tg_cache/swhforest_v1/<scope_hash>.swhf` using `AnchoredDirectory` path
//! confinement, atomic temp+replace writes, and machine-keyed HMAC-SHA256 authentication.
//!
//! ZERO FALSE NEGATIVES CONTRACT:
//! Query bitmask extraction is strictly conservative. Any wildcard/metavariable-only pattern,
//! parse-error/fallback pattern, or non-strict pattern (`Template`, `Relaxed`, `Signature`)
//! produces query bitmask `0`, which never prunes any candidate file.

use crate::index_cache::{resolve_repo_root, scope_hash};
use crate::safe_write::AnchoredDirectory;
use anyhow::Result;
use ast_grep_core::{
    language::Language,
    matcher::{Matcher, PatternNode},
    tree_sitter::LanguageExt,
    MatchStrictness, Pattern,
};
use ast_grep_language::SupportLang;
use hmac::{Hmac, Mac};
use rayon::prelude::*;
use sha2::{Digest, Sha256};
use std::collections::hash_map::RandomState;
use std::collections::HashMap;
use std::ffi::OsStr;
use std::hash::{BuildHasher, Hasher};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::UNIX_EPOCH;

type HmacSha256 = Hmac<Sha256>;

const CACHE_DIR_NAME: &str = ".tg_cache";
const SWHFOREST_SUBDIR_NAME: &str = "swhforest_v1";
const GITIGNORE_NAME: &str = ".gitignore";
const GITIGNORE_CONTENT: &[u8] = b"*\n";
const SWHFOREST_MAGIC: &[u8; 8] = b"SWHF2\0\0\0";
const SWHFOREST_FORMAT_VERSION: u32 = 2;
const SWHFOREST_HMAC_LEN: usize = 32;
const SWHFOREST_HMAC_CONTEXT: &[u8] = b"tensor-grep-swhforest-v2\0";
const MAX_SWHFOREST_CACHE_BYTES: usize = 16 * 1024 * 1024;
const MAX_SWHFOREST_CACHE_ENTRIES: usize = 50_000;
const MAX_SWHFOREST_PATH_BYTES: usize = 4096;
const MAX_SIGNATURE_SOURCE_BYTES: u64 = 16 * 1024 * 1024;
const KEY_APP_DIR: &str = "tensor-grep";
const KEY_FILE_NAME: &str = "swhforest_v2.key";
const KEY_LEN: usize = 32;

static SWHFOREST_MACHINE_KEY: OnceLock<Option<[u8; KEY_LEN]>> = OnceLock::new();

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct SwhForestFilterStats {
    pub total_candidates: usize,
    pub pruned_files: usize,
    pub evaluated_files: usize,
    pub cache_hits: usize,
    pub cache_misses: usize,
    pub query_bits: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct CachedFileEntry {
    mtime_ns: u64,
    change_time_ns: u64,
    size: u64,
    bits: u64,
}

#[derive(Debug, Clone, Default)]
struct SwhForestCache {
    entries: HashMap<(u8, String), CachedFileEntry>,
}

pub fn swhforest_enabled() -> bool {
    let raw = std::env::var("TG_SWHFOREST").unwrap_or_else(|_| "1".to_string());
    !matches!(
        raw.trim().to_ascii_lowercase().as_str(),
        "0" | "false" | "no" | "off"
    )
}

pub fn swhforest_telemetry_enabled() -> bool {
    std::env::var("TG_SWHFOREST_TELEMETRY").is_ok_and(|v| v.trim() == "1")
}

pub fn emit_swhforest_telemetry(stats: &SwhForestFilterStats) {
    if swhforest_telemetry_enabled() {
        eprintln!(
            "[swhforest] total={} pruned={} evaluated={} cache_hits={} cache_misses={} query_bits=0x{:016x}",
            stats.total_candidates,
            stats.pruned_files,
            stats.evaluated_files,
            stats.cache_hits,
            stats.cache_misses,
            stats.query_bits
        );
    }
}

#[inline]
pub fn lang_tag(lang: SupportLang) -> u8 {
    match lang {
        SupportLang::Python => 1,
        SupportLang::JavaScript => 2,
        SupportLang::TypeScript => 3,
        SupportLang::Rust => 4,
        SupportLang::Go => 5,
        _ => 0,
    }
}

#[inline]
fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9e37_79b9_7f4a_7c15);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    x ^ (x >> 31)
}

#[inline]
fn kind_bit(tag: u8, kind_id: u16) -> u64 {
    let key = ((tag as u64) << 16) | (kind_id as u64);
    1u64 << (splitmix64(key) & 63)
}

#[inline]
fn bigram_bit(tag: u8, parent_kind_id: u16, child_kind_id: u16) -> u64 {
    let key = ((tag as u64) << 32) | ((parent_kind_id as u64) << 16) | (child_kind_id as u64);
    1u64 << (splitmix64(key ^ 0x517c_c1b7_2722_0a95) & 63)
}

#[inline]
fn is_valid_kind_id(kind_id: u16) -> bool {
    kind_id != 0 && kind_id != u16::MAX
}

fn comment_kind_ids(lang: SupportLang) -> [u16; 3] {
    [
        lang.kind_to_id("comment"),
        lang.kind_to_id("line_comment"),
        lang.kind_to_id("block_comment"),
    ]
}

#[inline]
fn is_comment_kind(kind_id: u16, comment_kinds: &[u16; 3]) -> bool {
    kind_id != 0 && comment_kinds.contains(&kind_id)
}

/// Computes the 64-bit AST structural summary bitset (named node kinds + parent->child
/// internal bigrams) for `source`.
pub fn compute_ast_signature(source: &str, lang: SupportLang) -> u64 {
    let tag = lang_tag(lang);
    if tag == 0 || source.is_empty() {
        return 0;
    }

    let ast = lang.ast_grep(source);
    let mut bits = 0u64;
    for node in ast.root().dfs() {
        if !node.is_named() {
            continue;
        }
        let kind_id = node.kind_id();
        if !is_valid_kind_id(kind_id) {
            continue;
        }
        bits |= kind_bit(tag, kind_id);

        if !node.is_leaf() {
            for child in node.children() {
                if child.is_named() && !child.is_leaf() {
                    let child_kind = child.kind_id();
                    if is_valid_kind_id(child_kind) {
                        bits |= bigram_bit(tag, kind_id, child_kind);
                    }
                }
            }
        }
    }
    bits
}

/// Conservatively extracts the required 64-bit structural query bitmask from `pattern`.
///
/// Returns `0` (never prune) whenever the pattern has a fallback matcher, parse errors,
/// non-strict matching (`Template`, `Relaxed`, `Signature`), or contains no guaranteed named AST
/// nodes (e.g. `$X`).
pub fn extract_pattern_query_bits(pattern: &Pattern, lang: SupportLang, has_fallback: bool) -> u64 {
    let tag = lang_tag(lang);
    if tag == 0 || has_fallback || pattern.has_error() {
        return 0;
    }
    if !matches!(
        pattern.strictness,
        MatchStrictness::Cst | MatchStrictness::Smart | MatchStrictness::Ast
    ) {
        return 0;
    }

    let comment_kinds = comment_kind_ids(lang);
    let mut bits = 0u64;
    if let Some(potential) = pattern.potential_kinds() {
        if potential.len() == 1 {
            if let Some(root_kind) = potential.iter().next() {
                if let Ok(kind_u16) = u16::try_from(root_kind) {
                    if !is_valid_kind_id(kind_u16) {
                        return 0;
                    }
                    if lang.get_ts_language().node_kind_is_named(kind_u16)
                        && !is_comment_kind(kind_u16, &comment_kinds)
                    {
                        bits |= kind_bit(tag, kind_u16);
                    }
                }
            }
        }
    }

    if !collect_pattern_node_bits(&pattern.node, tag, &comment_kinds, &mut bits) {
        return 0;
    }
    bits
}

fn collect_pattern_node_bits(
    node: &PatternNode,
    tag: u8,
    comment_kinds: &[u16; 3],
    bits: &mut u64,
) -> bool {
    match node {
        PatternNode::MetaVar { .. } => true,
        PatternNode::Terminal {
            is_named, kind_id, ..
        } => {
            if !is_valid_kind_id(*kind_id) {
                return false;
            }
            if *is_named && !is_comment_kind(*kind_id, comment_kinds) {
                *bits |= kind_bit(tag, *kind_id);
            }
            true
        }
        PatternNode::Internal { kind_id, children } => {
            if !is_valid_kind_id(*kind_id) {
                return false;
            }
            let parent_is_comment = is_comment_kind(*kind_id, comment_kinds);
            if !parent_is_comment {
                *bits |= kind_bit(tag, *kind_id);
            }
            for child in children {
                if let PatternNode::Internal {
                    kind_id: child_kind,
                    children: child_children,
                } = child
                {
                    if !is_valid_kind_id(*child_kind) {
                        return false;
                    }
                    if !parent_is_comment
                        && !is_comment_kind(*child_kind, comment_kinds)
                        && !child_children.is_empty()
                    {
                        *bits |= bigram_bit(tag, *kind_id, *child_kind);
                    }
                }
                if !collect_pattern_node_bits(child, tag, comment_kinds, bits) {
                    return false;
                }
            }
            true
        }
    }
}

fn generate_random_key_bytes() -> [u8; KEY_LEN] {
    let mut hasher = Sha256::new();
    hasher.update(b"tensor-grep-swhforest-key-seed\0");
    hasher.update(std::process::id().to_le_bytes());
    let now_ns = std::time::SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    hasher.update(now_ns.to_le_bytes());
    for i in 0..8u64 {
        let state = RandomState::new();
        let mut h = state.build_hasher();
        h.write_u64(i);
        hasher.update(h.finish().to_le_bytes());
    }
    hasher.finalize().into()
}

fn derive_mac_key(secret: &[u8; KEY_LEN]) -> [u8; KEY_LEN] {
    let mut hasher = Sha256::new();
    hasher.update(SWHFOREST_HMAC_CONTEXT);
    hasher.update(secret);
    hasher.finalize().into()
}

fn open_user_state_app_dir() -> Result<AnchoredDirectory> {
    #[cfg(windows)]
    {
        let root = std::env::var_os("LOCALAPPDATA")
            .map(PathBuf::from)
            .ok_or_else(|| anyhow::anyhow!("LOCALAPPDATA unavailable"))?;
        let canonical = std::fs::canonicalize(&root).unwrap_or(root);
        let anchored = AnchoredDirectory::open(&canonical)?;
        anchored.open_or_create_child(OsStr::new(KEY_APP_DIR))
    }
    #[cfg(unix)]
    {
        if let Some(xdg) = std::env::var_os("XDG_STATE_HOME").map(PathBuf::from) {
            let canonical = std::fs::canonicalize(&xdg).unwrap_or(xdg);
            let anchored = AnchoredDirectory::open(&canonical)?;
            return anchored.open_or_create_child(OsStr::new(KEY_APP_DIR));
        }
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .ok_or_else(|| anyhow::anyhow!("HOME unavailable"))?;
        let canonical = std::fs::canonicalize(&home).unwrap_or(home);
        let home_dir = AnchoredDirectory::open(&canonical)?;
        let local_dir = home_dir.open_or_create_child(OsStr::new(".local"))?;
        let state_dir = local_dir.open_or_create_child(OsStr::new("state"))?;
        state_dir.open_or_create_child(OsStr::new(KEY_APP_DIR))
    }
    #[cfg(not(any(windows, unix)))]
    {
        anyhow::bail!("unsupported platform for swhforest machine key")
    }
}

fn read_exact_key_file(dir: &AnchoredDirectory, name: &OsStr) -> Result<[u8; KEY_LEN]> {
    let file = dir.open_regular_file(name)?;
    let mut buf = Vec::with_capacity(KEY_LEN + 1);
    file.take((KEY_LEN + 1) as u64).read_to_end(&mut buf)?;
    if buf.len() != KEY_LEN {
        anyhow::bail!("invalid swhforest machine key length: {}", buf.len());
    }
    let mut out = [0u8; KEY_LEN];
    out.copy_from_slice(&buf);
    Ok(out)
}

fn load_or_create_machine_key() -> Option<[u8; KEY_LEN]> {
    let dir = open_user_state_app_dir().ok()?;
    let key_name = OsStr::new(KEY_FILE_NAME);
    if let Ok(secret) = read_exact_key_file(&dir, key_name) {
        return Some(derive_mac_key(&secret));
    }
    let target = dir.target(key_name).ok()?;
    let fresh = generate_random_key_bytes();
    let _ = target.publish_atomic_new(&fresh);
    let secret = read_exact_key_file(&dir, key_name).ok()?;
    Some(derive_mac_key(&secret))
}

fn machine_mac_key(repo_root: &Path) -> Option<[u8; KEY_LEN]> {
    #[cfg(windows)]
    if let Some(local_app_data) = std::env::var_os("LOCALAPPDATA").map(PathBuf::from) {
        let canon = std::fs::canonicalize(&local_app_data).unwrap_or(local_app_data);
        if canon.starts_with(repo_root) {
            return None;
        }
    }
    #[cfg(unix)]
    if let Some(home) = std::env::var_os("HOME").map(PathBuf::from) {
        let canon = std::fs::canonicalize(&home).unwrap_or(home);
        if canon.starts_with(repo_root) {
            return None;
        }
    }
    *SWHFOREST_MACHINE_KEY.get_or_init(load_or_create_machine_key)
}

fn compute_cache_hmac(mac_key: &[u8; KEY_LEN], payload: &[u8]) -> Option<[u8; SWHFOREST_HMAC_LEN]> {
    let mut mac = HmacSha256::new_from_slice(mac_key).ok()?;
    mac.update(SWHFOREST_HMAC_CONTEXT);
    mac.update(payload);
    let bytes = mac.finalize().into_bytes();
    let mut out = [0u8; SWHFOREST_HMAC_LEN];
    out.copy_from_slice(&bytes);
    Some(out)
}

fn verify_cache_hmac(mac_key: &[u8; KEY_LEN], payload: &[u8], tag: &[u8]) -> bool {
    let Ok(mut mac) = HmacSha256::new_from_slice(mac_key) else {
        return false;
    };
    mac.update(SWHFOREST_HMAC_CONTEXT);
    mac.update(payload);
    mac.verify_slice(tag).is_ok()
}

pub fn resolve_swhforest_cache_path(scope_dir: &Path) -> (PathBuf, PathBuf, PathBuf) {
    let canonical_scope =
        std::fs::canonicalize(scope_dir).unwrap_or_else(|_| scope_dir.to_path_buf());
    let repo_root = resolve_repo_root(&canonical_scope);
    let file_name = format!("{}.swhf", scope_hash(&canonical_scope));
    let cache_path = repo_root
        .join(CACHE_DIR_NAME)
        .join(SWHFOREST_SUBDIR_NAME)
        .join(&file_name);
    (repo_root, canonical_scope, cache_path)
}

pub fn ensure_swhforest_dir_anchored(repo_root: &Path) -> Result<AnchoredDirectory> {
    let root_dir = AnchoredDirectory::open(repo_root)?;
    let cache_dir = root_dir.open_or_create_child(OsStr::new(CACHE_DIR_NAME))?;
    let gitignore = cache_dir.target(OsStr::new(GITIGNORE_NAME))?;
    if gitignore.metadata().is_err() {
        if let Err(err) = gitignore.publish_atomic_new(GITIGNORE_CONTENT) {
            let recheck = cache_dir.target(OsStr::new(GITIGNORE_NAME))?;
            if recheck.metadata().is_err() {
                return Err(err.error);
            }
        }
    }
    cache_dir.open_or_create_child(OsStr::new(SWHFOREST_SUBDIR_NAME))
}

fn load_confined_cache(
    cache_path: &Path,
    mac_key: &[u8; KEY_LEN],
) -> Result<Option<SwhForestCache>> {
    let absolute = if cache_path.is_absolute() {
        cache_path.to_path_buf()
    } else {
        std::env::current_dir()?.join(cache_path)
    };
    let file_name = absolute
        .file_name()
        .ok_or_else(|| anyhow::anyhow!("{} has no file name", cache_path.display()))?;
    let parent = absolute
        .parent()
        .ok_or_else(|| anyhow::anyhow!("{} has no parent directory", cache_path.display()))?;
    let dir = match AnchoredDirectory::open(parent) {
        Ok(dir) => dir,
        Err(err) => {
            if err
                .downcast_ref::<std::io::Error>()
                .is_some_and(|io_err| io_err.kind() == std::io::ErrorKind::NotFound)
            {
                return Ok(None);
            }
            return Err(err);
        }
    };
    if let Err(err) = std::fs::symlink_metadata(dir.path().join(file_name)) {
        if err.kind() == std::io::ErrorKind::NotFound {
            return Ok(None);
        }
        return Err(err.into());
    }
    let file = dir.open_regular_file(file_name)?;
    let meta = file.metadata()?;
    if meta.len() > MAX_SWHFOREST_CACHE_BYTES as u64 {
        return Ok(None);
    }
    let mut bytes = Vec::with_capacity(meta.len() as usize);
    file.take(MAX_SWHFOREST_CACHE_BYTES as u64 + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > MAX_SWHFOREST_CACHE_BYTES {
        return Ok(None);
    }
    Ok(decode_cache(&bytes, mac_key))
}

fn save_confined_cache(
    repo_root: &Path,
    file_name: &OsStr,
    cache: &mut SwhForestCache,
    mac_key: &[u8; KEY_LEN],
) -> Result<()> {
    let dir = ensure_swhforest_dir_anchored(repo_root)?;
    let target = dir.target(file_name)?;
    let Some(payload) = encode_cache_bounded(cache, mac_key) else {
        return Ok(());
    };
    target.publish_atomic(&payload).map_err(|err| err.error)
}

fn evict_cache_entries_if_needed(cache: &mut SwhForestCache, max_entries: usize) {
    if cache.entries.len() <= max_entries {
        return;
    }
    let mut ranked: Vec<((u8, String), CachedFileEntry)> = cache.entries.drain().collect();
    ranked.sort_unstable_by(|a, b| {
        (b.1.change_time_ns, b.1.mtime_ns)
            .cmp(&(a.1.change_time_ns, a.1.mtime_ns))
            .then_with(|| a.0.cmp(&b.0))
    });
    ranked.truncate(max_entries);
    cache.entries = ranked.into_iter().collect();
}

fn encode_cache_payload(items: &[(&(u8, String), &CachedFileEntry)]) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(16 + items.len() * 56 + SWHFOREST_HMAC_LEN);
    out.extend_from_slice(SWHFOREST_MAGIC);
    out.extend_from_slice(&SWHFOREST_FORMAT_VERSION.to_le_bytes());
    let count = u32::try_from(items.len()).ok()?;
    out.extend_from_slice(&count.to_le_bytes());
    for ((tag, rel_path), entry) in items {
        let path_bytes = rel_path.as_bytes();
        if path_bytes.len() > MAX_SWHFOREST_PATH_BYTES {
            continue;
        }
        let path_len = u32::try_from(path_bytes.len()).ok()?;
        let entry_bytes = 1usize + 4 + path_bytes.len() + 32;
        if out
            .len()
            .checked_add(entry_bytes)?
            .checked_add(SWHFOREST_HMAC_LEN)?
            > MAX_SWHFOREST_CACHE_BYTES
        {
            return None;
        }
        out.push(*tag);
        out.extend_from_slice(&path_len.to_le_bytes());
        out.extend_from_slice(path_bytes);
        out.extend_from_slice(&entry.mtime_ns.to_le_bytes());
        out.extend_from_slice(&entry.change_time_ns.to_le_bytes());
        out.extend_from_slice(&entry.size.to_le_bytes());
        out.extend_from_slice(&entry.bits.to_le_bytes());
    }
    Some(out)
}

fn encode_cache_bounded(cache: &mut SwhForestCache, mac_key: &[u8; KEY_LEN]) -> Option<Vec<u8>> {
    evict_cache_entries_if_needed(cache, MAX_SWHFOREST_CACHE_ENTRIES);
    // Drop entries whose path exceeds MAX_SWHFOREST_PATH_BYTES so count matches serialized items.
    cache
        .entries
        .retain(|(_, rel_path), _| rel_path.len() <= MAX_SWHFOREST_PATH_BYTES);

    let mut ranked: Vec<(&(u8, String), &CachedFileEntry)> = cache.entries.iter().collect();
    ranked.sort_unstable_by(|a, b| {
        (b.1.change_time_ns, b.1.mtime_ns)
            .cmp(&(a.1.change_time_ns, a.1.mtime_ns))
            .then_with(|| a.0.cmp(b.0))
    });

    while !ranked.is_empty() {
        let mut sorted_subset = ranked.clone();
        sorted_subset.sort_unstable_by(|a, b| a.0.cmp(b.0));
        if let Some(mut payload) = encode_cache_payload(&sorted_subset) {
            let mac = compute_cache_hmac(mac_key, &payload)?;
            payload.extend_from_slice(&mac);
            return Some(payload);
        }
        // Over byte budget: drop oldest 25% (at least 1) and retry.
        let drop_count = (ranked.len() / 4).max(1);
        ranked.truncate(ranked.len().saturating_sub(drop_count));
    }
    let mut payload = encode_cache_payload(&[])?;
    let mac = compute_cache_hmac(mac_key, &payload)?;
    payload.extend_from_slice(&mac);
    Some(payload)
}

fn decode_cache(bytes: &[u8], mac_key: &[u8; KEY_LEN]) -> Option<SwhForestCache> {
    if bytes.len() > MAX_SWHFOREST_CACHE_BYTES || bytes.len() < 16 + SWHFOREST_HMAC_LEN {
        return None;
    }
    let (payload, mac_tag) = bytes.split_at(bytes.len() - SWHFOREST_HMAC_LEN);
    if !verify_cache_hmac(mac_key, payload, mac_tag) {
        return None;
    }
    if payload.len() < 16 || &payload[..8] != SWHFOREST_MAGIC {
        return None;
    }
    let version = u32::from_le_bytes(payload[8..12].try_into().ok()?);
    if version != SWHFOREST_FORMAT_VERSION {
        return None;
    }
    let count = u32::from_le_bytes(payload[12..16].try_into().ok()?) as usize;
    if count > MAX_SWHFOREST_CACHE_ENTRIES {
        return None;
    }
    let mut cursor = 16usize;
    let mut entries = HashMap::with_capacity(count);
    for _ in 0..count {
        if cursor.checked_add(5)? > payload.len() {
            return None;
        }
        let tag = payload[cursor];
        cursor += 1;
        let path_len = u32::from_le_bytes(payload[cursor..cursor + 4].try_into().ok()?) as usize;
        cursor += 4;
        if path_len > MAX_SWHFOREST_PATH_BYTES {
            return None;
        }
        let next_cursor = cursor.checked_add(path_len)?.checked_add(32)?;
        if next_cursor > payload.len() {
            return None;
        }
        let rel_path = std::str::from_utf8(&payload[cursor..cursor + path_len])
            .ok()?
            .to_string();
        cursor += path_len;
        let mtime_ns = u64::from_le_bytes(payload[cursor..cursor + 8].try_into().ok()?);
        let change_time_ns = u64::from_le_bytes(payload[cursor + 8..cursor + 16].try_into().ok()?);
        let size = u64::from_le_bytes(payload[cursor + 16..cursor + 24].try_into().ok()?);
        let bits = u64::from_le_bytes(payload[cursor + 24..cursor + 32].try_into().ok()?);
        cursor += 32;
        entries.insert(
            (tag, rel_path),
            CachedFileEntry {
                mtime_ns,
                change_time_ns,
                size,
                bits,
            },
        );
    }
    if cursor != payload.len() {
        return None;
    }
    Some(SwhForestCache { entries })
}

fn normalize_entry_key(file: &Path, canonical_scope: &Path) -> String {
    let canonical_file = std::fs::canonicalize(file).unwrap_or_else(|_| file.to_path_buf());
    let rel = canonical_file
        .strip_prefix(canonical_scope)
        .unwrap_or(&canonical_file);
    rel.to_string_lossy().replace('\\', "/")
}

#[cfg(windows)]
fn change_time_ns_from_file_handle(file: &std::fs::File) -> u64 {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Storage::FileSystem::{
        FileBasicInfo, GetFileInformationByHandleEx, FILE_BASIC_INFO,
    };

    const WINDOWS_EPOCH_DIFF_100NS: i64 = 116_444_736_000_000_000;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;

    let mut info: FILE_BASIC_INFO = unsafe { std::mem::zeroed() };
    let ok = unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle(),
            FileBasicInfo,
            (&mut info as *mut FILE_BASIC_INFO).cast(),
            std::mem::size_of::<FILE_BASIC_INFO>() as u32,
        )
    };
    if ok == 0 || (info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 || info.ChangeTime <= 0
    {
        return 0;
    }
    if info.ChangeTime > WINDOWS_EPOCH_DIFF_100NS {
        ((info.ChangeTime - WINDOWS_EPOCH_DIFF_100NS) as u64).saturating_mul(100)
    } else {
        info.ChangeTime as u64
    }
}

#[cfg(unix)]
fn change_time_ns_from_metadata(meta: &std::fs::Metadata) -> u64 {
    use std::os::unix::fs::MetadataExt;
    let total = (meta.ctime() as i128) * 1_000_000_000 + (meta.ctime_nsec() as i128);
    u64::try_from(total).unwrap_or(0)
}

#[cfg(windows)]
fn open_stat_handle(file: &Path) -> Option<std::fs::File> {
    use std::os::windows::fs::OpenOptionsExt;
    const FILE_READ_ATTRIBUTES: u32 = 0x80;
    const FILE_SHARE_ALL: u32 = 0x7;
    std::fs::OpenOptions::new()
        .access_mode(FILE_READ_ATTRIBUTES)
        .share_mode(FILE_SHARE_ALL)
        .open(file)
        .ok()
}

fn stat_from_open_file(handle: &std::fs::File) -> Option<(u64, u64, u64)> {
    let meta = handle.metadata().ok()?;
    let modified = meta.modified().ok()?;
    let mtime_ns = modified.duration_since(UNIX_EPOCH).ok()?.as_nanos() as u64;
    #[cfg(windows)]
    let change_time_ns = change_time_ns_from_file_handle(handle);
    #[cfg(unix)]
    let change_time_ns = change_time_ns_from_metadata(&meta);
    #[cfg(not(any(windows, unix)))]
    let change_time_ns = 0u64;
    Some((mtime_ns, change_time_ns, meta.len()))
}

fn file_stat_metadata(file: &Path) -> Option<(u64, u64, u64)> {
    #[cfg(windows)]
    {
        let handle = open_stat_handle(file)?;
        stat_from_open_file(&handle)
    }
    #[cfg(not(windows))]
    {
        let meta = std::fs::metadata(file).ok()?;
        let modified = meta.modified().ok()?;
        let mtime_ns = modified.duration_since(UNIX_EPOCH).ok()?.as_nanos() as u64;
        #[cfg(unix)]
        let change_time_ns = change_time_ns_from_metadata(&meta);
        #[cfg(not(unix))]
        let change_time_ns = 0u64;
        Some((mtime_ns, change_time_ns, meta.len()))
    }
}

fn compute_signature_and_stat_from_disk(file: &Path, lang: SupportLang) -> CachedFileEntry {
    let Ok(mut handle) = std::fs::File::open(file) else {
        return CachedFileEntry {
            mtime_ns: 0,
            change_time_ns: 0,
            size: 0,
            bits: u64::MAX,
        };
    };
    let Some((mtime_ns, change_time_ns, meta_size)) = stat_from_open_file(&handle) else {
        return CachedFileEntry {
            mtime_ns: 0,
            change_time_ns: 0,
            size: 0,
            bits: u64::MAX,
        };
    };
    if meta_size == 0 {
        return CachedFileEntry {
            mtime_ns,
            change_time_ns,
            size: 0,
            bits: 0,
        };
    }
    if meta_size > MAX_SIGNATURE_SOURCE_BYTES {
        return CachedFileEntry {
            mtime_ns,
            change_time_ns,
            size: meta_size,
            bits: u64::MAX,
        };
    }
    let mut bytes = Vec::with_capacity(meta_size as usize);
    if (&mut handle)
        .take(MAX_SIGNATURE_SOURCE_BYTES + 1)
        .read_to_end(&mut bytes)
        .is_err()
    {
        return CachedFileEntry {
            mtime_ns,
            change_time_ns,
            size: meta_size,
            bits: u64::MAX,
        };
    }
    let actual_size = bytes.len() as u64;
    if actual_size > MAX_SIGNATURE_SOURCE_BYTES {
        return CachedFileEntry {
            mtime_ns,
            change_time_ns,
            size: actual_size,
            bits: u64::MAX,
        };
    }
    if bytes.is_empty() || bytes[..bytes.len().min(8192)].contains(&0) {
        return CachedFileEntry {
            mtime_ns,
            change_time_ns,
            size: actual_size,
            bits: 0,
        };
    }
    let Ok(source) = std::str::from_utf8(&bytes) else {
        return CachedFileEntry {
            mtime_ns,
            change_time_ns,
            size: actual_size,
            bits: u64::MAX,
        };
    };
    CachedFileEntry {
        mtime_ns,
        change_time_ns,
        size: actual_size,
        bits: compute_ast_signature(source, lang),
    }
}

/// Filters `files` against the SWHForest 64-bit structural summary cache rooted at `scope_dir`.
///
/// Updates the on-disk `.tg_cache/swhforest_v1/<hash>.swhf` cache incrementally for any added or
/// modified files. If `query_bits == 0` (wildcard/metavariable/error/fallback/non-strict pattern),
/// skips pruning entirely while still returning accurate stats.
pub fn filter_candidates_with_stats(
    scope_dir: &Path,
    lang: SupportLang,
    files: &[PathBuf],
    query_bits: u64,
) -> (Vec<PathBuf>, SwhForestFilterStats) {
    let total_candidates = files.len();
    if total_candidates == 0 || !swhforest_enabled() || query_bits == 0 {
        let stats = SwhForestFilterStats {
            total_candidates,
            pruned_files: 0,
            evaluated_files: total_candidates,
            cache_hits: 0,
            cache_misses: 0,
            query_bits,
        };
        emit_swhforest_telemetry(&stats);
        return (files.to_vec(), stats);
    }

    let tag = lang_tag(lang);
    let (repo_root, canonical_scope, cache_path) = resolve_swhforest_cache_path(scope_dir);
    let mac_key = machine_mac_key(&repo_root);
    let mut cache = match mac_key.as_ref() {
        Some(key) => match load_confined_cache(&cache_path, key) {
            Ok(Some(c)) => c,
            Ok(None) => SwhForestCache::default(),
            Err(_) => {
                // Refused symlink/junction or unreadable cache: fail-open without touching cache path.
                let stats = SwhForestFilterStats {
                    total_candidates,
                    pruned_files: 0,
                    evaluated_files: total_candidates,
                    cache_hits: 0,
                    cache_misses: 0,
                    query_bits,
                };
                emit_swhforest_telemetry(&stats);
                return (files.to_vec(), stats);
            }
        },
        None => SwhForestCache::default(),
    };

    struct KeyedStat {
        idx: usize,
        rel_key: String,
        stat: Option<(u64, u64, u64)>,
    }

    let keyed_stats: Vec<KeyedStat> = files
        .par_iter()
        .enumerate()
        .map(|(idx, file)| KeyedStat {
            idx,
            rel_key: normalize_entry_key(file, &canonical_scope),
            stat: file_stat_metadata(file),
        })
        .collect();

    let mut file_bits = vec![u64::MAX; total_candidates];
    let mut to_parse: Vec<(usize, String)> = Vec::new();
    let mut cache_hits = 0usize;

    for item in keyed_stats {
        if let Some((mtime_ns, change_time_ns, size)) = item.stat {
            if change_time_ns != 0 {
                if let Some(entry) = cache.entries.get(&(tag, item.rel_key.clone())) {
                    if entry.change_time_ns != 0
                        && entry.mtime_ns == mtime_ns
                        && entry.change_time_ns == change_time_ns
                        && entry.size == size
                    {
                        file_bits[item.idx] = entry.bits;
                        cache_hits += 1;
                        continue;
                    }
                }
            }
            to_parse.push((item.idx, item.rel_key));
        } else {
            file_bits[item.idx] = u64::MAX;
        }
    }

    let cache_misses = to_parse.len();
    let dirty = !to_parse.is_empty();
    if dirty {
        let computed: Vec<(usize, String, CachedFileEntry)> = to_parse
            .into_par_iter()
            .map(|(idx, rel_key)| {
                let entry = compute_signature_and_stat_from_disk(&files[idx], lang);
                (idx, rel_key, entry)
            })
            .collect();

        for (idx, rel_key, entry) in computed {
            file_bits[idx] = entry.bits;
            if entry.bits != u64::MAX && entry.change_time_ns != 0 {
                cache.entries.insert((tag, rel_key), entry);
            }
        }
        if let (Some(key), Some(file_name)) = (mac_key.as_ref(), cache_path.file_name()) {
            let _ = save_confined_cache(&repo_root, file_name, &mut cache, key);
        }
    }

    let mut survivors = Vec::with_capacity(total_candidates);
    for (idx, file) in files.iter().enumerate() {
        if (file_bits[idx] & query_bits) == query_bits {
            survivors.push(file.clone());
        }
    }
    let evaluated_files = survivors.len();
    let pruned_files = total_candidates.saturating_sub(evaluated_files);
    let stats = SwhForestFilterStats {
        total_candidates,
        pruned_files,
        evaluated_files,
        cache_hits,
        cache_misses,
        query_bits,
    };
    emit_swhforest_telemetry(&stats);
    (survivors, stats)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::time::Duration;
    use tempfile::tempdir;

    #[test]
    fn swhforest_query_bits_guarantee_zero_false_negatives_and_wildcard_safety() {
        let wildcard = Pattern::try_new("$X", SupportLang::Python).unwrap();
        assert_eq!(
            extract_pattern_query_bits(&wildcard, SupportLang::Python, false),
            0
        );

        let fallback_pat = Pattern::try_new("def $F(): return $X", SupportLang::Python).unwrap();
        assert_eq!(
            extract_pattern_query_bits(&fallback_pat, SupportLang::Python, true),
            0
        );

        for strictness in [
            MatchStrictness::Template,
            MatchStrictness::Relaxed,
            MatchStrictness::Signature,
        ] {
            let non_strict = Pattern::try_new("def $F(): return $X", SupportLang::Python)
                .unwrap()
                .with_strictness(strictness);
            assert_eq!(
                extract_pattern_query_bits(&non_strict, SupportLang::Python, false),
                0
            );
        }

        // Strict modes (Cst, Smart, Ast) extract valid conservative bits across 5 languages.
        let cases: &[(&str, SupportLang, &str, &str)] = &[
            (
                "def $F($$$ARGS): return $EXPR",
                SupportLang::Python,
                "def add(x, y):\n    return x + y\n",
                "x = 1 + 2\nprint(x)\n",
            ),
            (
                "function $F($$$ARGS) { $$$BODY }",
                SupportLang::JavaScript,
                "function greet(name) { return name; }\n",
                "const obj = { a: 1, b: 2 };\n",
            ),
            (
                "function $F($$$): $T { $$$BODY }",
                SupportLang::TypeScript,
                "function greet(name: string): string { return name; }\n",
                "export interface Config { port: number; }\n",
            ),
            (
                "fn $F($$$ARGS) { $$$BODY }",
                SupportLang::Rust,
                "fn run(x: i32) { let _ = x; }\n",
                "pub struct Point { x: i32, y: i32 }\n",
            ),
            (
                "func $F($$$ARGS) $T { $$$BODY }",
                SupportLang::Go,
                "package main\nfunc run(x int) int { return x }\n",
                "package main\ntype Point struct { X int }\n",
            ),
        ];

        for &(pat_src, lang, matching_src, non_matching_src) in cases {
            for strictness in [
                MatchStrictness::Cst,
                MatchStrictness::Smart,
                MatchStrictness::Ast,
            ] {
                let pat = Pattern::try_new(pat_src, lang)
                    .unwrap()
                    .with_strictness(strictness);
                let q_bits = extract_pattern_query_bits(&pat, lang, false);
                assert_ne!(q_bits, 0, "expected non-zero bits for {pat_src}");
                let ast = lang.ast_grep(matching_src);
                assert!(
                    ast.root().find(pat.clone()).is_some(),
                    "test fixture did not actually match {pat_src}"
                );
                let match_bits = compute_ast_signature(matching_src, lang);
                assert_eq!(
                    match_bits & q_bits,
                    q_bits,
                    "false negative for pattern {pat_src} on {matching_src}"
                );
                let _non_match_bits = compute_ast_signature(non_matching_src, lang);
            }
        }
    }

    #[test]
    fn swhforest_matcher_parity_relaxed_comments_metavars_and_nested_expressions() {
        // Relaxed pattern with comment vs commentless/commented files: actual_match => subset!
        let relaxed_cases: &[(&str, SupportLang, &str)] = &[
            (
                "$F($X)",
                SupportLang::JavaScript,
                "foo(bar /* trailing */);\n",
            ),
            (
                "def $F($X): return $Y",
                SupportLang::Python,
                "def f(a):\n    return a + 1\n",
            ),
            (
                "$A.$B($$$ARGS)",
                SupportLang::TypeScript,
                "client.request(url, { timeout: 5 });\n",
            ),
            (
                "($A + $B) * $C",
                SupportLang::Rust,
                "fn calc(x: i32, y: i32, z: i32) -> i32 { (x + y) * z }\n",
            ),
            (
                "if $COND { return $VAL }",
                SupportLang::Go,
                "package p\nfunc f(ok bool) int { if ok { return 1 }; return 0 }\n",
            ),
        ];

        // Non-vacuous matcher parity: comment-bearing pattern under Relaxed mode must match
        // a commented target while extracting 0 bits (and never fail-closed on commentless source).
        let comment_relaxed_pat = Pattern::try_new("foo(/* c */ $X)", SupportLang::JavaScript)
            .unwrap()
            .with_strictness(MatchStrictness::Relaxed);
        let commented_js = "foo(/* c */ bar);\n";
        let commentless_js = "foo(bar);\n";
        assert!(
            SupportLang::JavaScript
                .ast_grep(commented_js)
                .root()
                .find(comment_relaxed_pat.clone())
                .is_some(),
            "expected Relaxed comment-bearing pattern to match commented source"
        );
        let comment_q_bits =
            extract_pattern_query_bits(&comment_relaxed_pat, SupportLang::JavaScript, false);
        assert_eq!(comment_q_bits, 0);
        assert_eq!(
            compute_ast_signature(commentless_js, SupportLang::JavaScript) & comment_q_bits,
            comment_q_bits
        );

        for &(pat_src, lang, source) in relaxed_cases {
            let mut matched_any = false;
            for strictness in [
                MatchStrictness::Cst,
                MatchStrictness::Smart,
                MatchStrictness::Ast,
                MatchStrictness::Relaxed,
                MatchStrictness::Signature,
                MatchStrictness::Template,
            ] {
                let pat = Pattern::try_new(pat_src, lang)
                    .unwrap()
                    .with_strictness(strictness);
                let ast = lang.ast_grep(source);
                let actual_match = ast.root().find(pat.clone()).is_some();
                let q_bits = extract_pattern_query_bits(&pat, lang, false);
                let file_bits = compute_ast_signature(source, lang);
                if actual_match {
                    matched_any = true;
                    assert_eq!(
                        file_bits & q_bits,
                        q_bits,
                        "false negative for pat={pat_src} lang={lang:?}"
                    );
                }
            }
            assert!(
                matched_any,
                "fixture never matched pat={pat_src} lang={lang:?}"
            );
        }
    }

    #[test]
    fn swhforest_cache_persists_invalidates_on_edit_and_prunes_non_matching_files() {
        let dir = tempdir().unwrap();
        let repo = dir.path();
        fs::create_dir_all(repo.join(".git")).unwrap();

        let match_py = repo.join("match.py");
        let skip_py = repo.join("skip.py");
        let data_py = repo.join("data.py");
        fs::write(&match_py, "def compute(x):\n    return x * 2\n").unwrap();
        fs::write(&skip_py, "CONFIG = {'timeout': 30, 'retries': 3}\n").unwrap();
        fs::write(&data_py, "ITEMS = [1, 2, 3, 4]\n").unwrap();

        let files = vec![data_py.clone(), match_py.clone(), skip_py.clone()];
        let pat = Pattern::try_new("def $F($$$ARGS): return $EXPR", SupportLang::Python).unwrap();
        let q_bits = extract_pattern_query_bits(&pat, SupportLang::Python, false);
        assert_ne!(q_bits, 0);

        let (survivors1, stats1) =
            filter_candidates_with_stats(repo, SupportLang::Python, &files, q_bits);
        assert_eq!(stats1.total_candidates, 3);
        assert_eq!(stats1.cache_misses, 3);
        assert_eq!(stats1.cache_hits, 0);
        assert!(survivors1.contains(&match_py));
        assert!(stats1.pruned_files >= 1);

        let (_repo_root, _scope, cache_path) = resolve_swhforest_cache_path(repo);
        assert!(cache_path.is_file());
        assert!(repo.join(".tg_cache").join(".gitignore").is_file());

        // Second run is warm: 3 cache hits, 0 misses.
        let (survivors2, stats2) =
            filter_candidates_with_stats(repo, SupportLang::Python, &files, q_bits);
        assert_eq!(stats2.cache_hits, 3);
        assert_eq!(stats2.cache_misses, 0);
        assert_eq!(survivors2, survivors1);

        // Editing skip_py to add a matching function invalidates its entry and catches it.
        std::thread::sleep(Duration::from_millis(25));
        fs::write(&skip_py, "def newly_added(z):\n    return z + 99\n").unwrap();
        let (survivors3, stats3) =
            filter_candidates_with_stats(repo, SupportLang::Python, &files, q_bits);
        assert_eq!(stats3.cache_hits, 2);
        assert_eq!(stats3.cache_misses, 1);
        assert!(survivors3.contains(&match_py));
        assert!(survivors3.contains(&skip_py));
    }

    #[test]
    fn swhforest_cache_rejects_tampered_mac_and_detects_same_size_restored_mtime_edit() {
        let dir = tempdir().unwrap();
        let repo = dir.path();
        fs::create_dir_all(repo.join(".git")).unwrap();

        let target_py = repo.join("target.py");
        let original = "val = 1234567890 + 999\n";
        let edited = "def f(x): return x + 1\n";
        assert_eq!(original.len(), edited.len());
        fs::write(&target_py, original).unwrap();
        let original_mtime = fs::metadata(&target_py).unwrap().modified().unwrap();

        let pat = Pattern::try_new("def $F($$$ARGS): return $EXPR", SupportLang::Python).unwrap();
        let q_bits = extract_pattern_query_bits(&pat, SupportLang::Python, false);
        assert_ne!(q_bits, 0);

        let files = vec![target_py.clone()];
        let (survivors1, stats1) =
            filter_candidates_with_stats(repo, SupportLang::Python, &files, q_bits);
        assert!(survivors1.is_empty());
        assert_eq!(stats1.cache_misses, 1);

        // Tamper the cached .swhf payload/MAC (poisoning bits to 0 or flipping a MAC byte).
        let (_root, _scope, cache_path) = resolve_swhforest_cache_path(repo);
        let mut raw = fs::read(&cache_path).unwrap();
        let last = raw.len() - 1;
        raw[last] ^= 0xFF;
        fs::write(&cache_path, &raw).unwrap();

        let (survivors_tampered, stats_tampered) =
            filter_candidates_with_stats(repo, SupportLang::Python, &files, q_bits);
        assert!(survivors_tampered.is_empty());
        assert_eq!(stats_tampered.cache_hits, 0);
        assert_eq!(stats_tampered.cache_misses, 1);

        // Same-size edit with restored mtime: NTFS ChangeTime / POSIX ctime detects it!
        std::thread::sleep(Duration::from_millis(25));
        fs::write(&target_py, edited).unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&target_py)
            .unwrap()
            .set_modified(original_mtime)
            .unwrap();

        let (survivors_edited, stats_edited) =
            filter_candidates_with_stats(repo, SupportLang::Python, &files, q_bits);
        assert_eq!(survivors_edited, vec![target_py]);
        assert_eq!(stats_edited.cache_hits, 0);
        assert_eq!(stats_edited.cache_misses, 1);
    }

    #[test]
    fn swhforest_cache_bounds_entries_and_bytes_on_encode_and_decode() {
        let key = [7u8; KEY_LEN];
        let mut cache = SwhForestCache::default();
        for i in 0..16u64 {
            cache.entries.insert(
                (1, format!("file_{i:02}.py")),
                CachedFileEntry {
                    mtime_ns: 100 + i,
                    change_time_ns: 200 + i,
                    size: 10,
                    bits: 1 << (i % 63),
                },
            );
        }
        evict_cache_entries_if_needed(&mut cache, 8);
        assert_eq!(cache.entries.len(), 8);
        assert!(cache.entries.contains_key(&(1, "file_15.py".to_string())));
        assert!(!cache.entries.contains_key(&(1, "file_00.py".to_string())));

        let payload = encode_cache_bounded(&mut cache, &key).unwrap();
        let decoded = decode_cache(&payload, &key).unwrap();
        assert_eq!(decoded.entries, cache.entries);

        // Tampered header count > MAX_SWHFOREST_CACHE_ENTRIES fails decode.
        let mut forged = [0u8; 64];
        forged[..8].copy_from_slice(SWHFOREST_MAGIC);
        forged[8..12].copy_from_slice(&SWHFOREST_FORMAT_VERSION.to_le_bytes());
        forged[12..16].copy_from_slice(&((MAX_SWHFOREST_CACHE_ENTRIES as u32) + 1).to_le_bytes());
        let mac = compute_cache_hmac(&key, &forged[..16]).unwrap();
        let mut over_limit = forged[..16].to_vec();
        over_limit.extend_from_slice(&mac);
        assert!(decode_cache(&over_limit, &key).is_none());
    }

    #[test]
    fn swhforest_cache_refuses_symlink_or_junction_and_recovers_from_corrupt_file() {
        let dir = tempdir().unwrap();
        let repo = dir.path().join("repo");
        let outside = dir.path().join("outside");
        fs::create_dir_all(repo.join(".git")).unwrap();
        fs::create_dir_all(&outside).unwrap();

        #[cfg(unix)]
        let linked = std::os::unix::fs::symlink(&outside, repo.join(".tg_cache")).is_ok();
        #[cfg(windows)]
        let linked = std::process::Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(repo.join(".tg_cache"))
            .arg(&outside)
            .output()
            .is_ok_and(|o| o.status.success());
        assert!(linked);

        assert!(ensure_swhforest_dir_anchored(&repo).is_err());

        // Corrupt cache file recovery in a clean repo.
        let clean_repo = dir.path().join("clean_repo");
        fs::create_dir_all(clean_repo.join(".git")).unwrap();
        let py_file = clean_repo.join("mod.py");
        fs::write(&py_file, "def ok(x):\n    return x\n").unwrap();
        let (_root, _scope, cache_path) = resolve_swhforest_cache_path(&clean_repo);
        fs::create_dir_all(cache_path.parent().unwrap()).unwrap();
        fs::write(&cache_path, b"CORRUPT_HEADER").unwrap();

        let pat = Pattern::try_new("def $F($$$ARGS): return $EXPR", SupportLang::Python).unwrap();
        let q_bits = extract_pattern_query_bits(&pat, SupportLang::Python, false);
        let (survivors, stats) = filter_candidates_with_stats(
            &clean_repo,
            SupportLang::Python,
            std::slice::from_ref(&py_file),
            q_bits,
        );
        assert_eq!(survivors, vec![py_file]);
        assert_eq!(stats.cache_misses, 1);
    }
}
