use super::*;
use crate::index_cache::ensure_dir_anchored;
use crate::index_mmap::{mmap_index_path, MmapIndex};
use std::fs::{self, FileTimes};
use std::time::SystemTime;
use tempfile::tempdir;

fn set_modified_time(path: &Path, time: SystemTime) {
    let file = fs::OpenOptions::new().write(true).open(path).unwrap();
    file.set_times(FileTimes::new().set_modified(time)).unwrap();
}

#[test]
fn test_c3_f1_incremental_rebuild_invalidates_metadata_preserving_swap_in_memory_and_mmap() {
    // Small top-level swap case
    {
        let dir = tempdir().unwrap();
        let a_path = dir.path().join("a.txt");
        let keep_path = dir.path().join("keep.txt");
        fs::write(&a_path, "alpha\n").unwrap();
        fs::write(&keep_path, "steady\n").unwrap();
        let orig_mtime = fs::metadata(&a_path).unwrap().modified().unwrap();

        let index_path = dir.path().join(".tg_index");
        let mmap_path = mmap_index_path(&index_path);
        let idx = TrigramIndex::build(dir.path()).unwrap();
        idx.save(&index_path).unwrap();
        let anchored_dir = ensure_dir_anchored(dir.path()).unwrap();
        MmapIndex::save_from_trigram_index_anchored(
            &idx,
            &anchored_dir,
            mmap_path.file_name().unwrap(),
        )
        .unwrap();

        // Metadata-preserving swap: identical size (6 bytes) and restored mtime
        fs::write(&a_path, "bravo\n").unwrap();
        set_modified_time(&a_path, orig_mtime);

        let loaded_idx = TrigramIndex::load(&index_path).unwrap();
        let loaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
        assert!(loaded_idx.staleness_reason(false).is_some());
        assert!(loaded_mmap.staleness_reason(false).is_some());

        let update = loaded_idx
            .rebuild_incremental_with_options(dir.path(), false)
            .unwrap();
        assert_eq!(update.stats.modified_files, 1);
        assert_eq!(update.stats.reused_files, 1);

        update.index.save(&index_path).unwrap();
        MmapIndex::save_from_trigram_index_anchored(
            &update.index,
            &anchored_dir,
            mmap_path.file_name().unwrap(),
        )
        .unwrap();

        let reloaded_idx = TrigramIndex::load(&index_path).unwrap();
        let reloaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
        assert!(reloaded_idx.staleness_reason(false).is_none());
        assert!(reloaded_mmap.staleness_reason(false).is_none());

        let bravo_idx = reloaded_idx.search("bravo", false, true).unwrap();
        assert_eq!(bravo_idx.len(), 1);
        assert!(bravo_idx[0].file.ends_with("a.txt"));

        let (bravo_mmap, _) = reloaded_mmap
            .search_with_binary_matches("bravo", false, true)
            .unwrap();
        assert_eq!(bravo_mmap.len(), 1);
        assert!(bravo_mmap[0].file.ends_with("a.txt"));

        assert!(reloaded_idx
            .search("alpha", false, true)
            .unwrap()
            .is_empty());
        let (alpha_mmap, _) = reloaded_mmap
            .search_with_binary_matches("alpha", false, true)
            .unwrap();
        assert!(alpha_mmap.is_empty());
    }

    // >8 KiB file whose final 6 bytes change with preserved mtime
    {
        let dir = tempdir().unwrap();
        let big_path = dir.path().join("big.txt");
        let keep_path = dir.path().join("keep.txt");
        let prefix = "x".repeat(9000);
        fs::write(&big_path, format!("{prefix}alpha\n")).unwrap();
        fs::write(&keep_path, "steady\n").unwrap();
        let orig_mtime = fs::metadata(&big_path).unwrap().modified().unwrap();

        let index_path = dir.path().join(".tg_index");
        let mmap_path = mmap_index_path(&index_path);
        let idx = TrigramIndex::build(dir.path()).unwrap();
        idx.save(&index_path).unwrap();
        let anchored_dir = ensure_dir_anchored(dir.path()).unwrap();
        MmapIndex::save_from_trigram_index_anchored(
            &idx,
            &anchored_dir,
            mmap_path.file_name().unwrap(),
        )
        .unwrap();

        fs::write(&big_path, format!("{prefix}bravo\n")).unwrap();
        set_modified_time(&big_path, orig_mtime);

        let loaded_idx = TrigramIndex::load(&index_path).unwrap();
        let loaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
        assert!(loaded_idx.staleness_reason(false).is_some());
        assert!(loaded_mmap.staleness_reason(false).is_some());

        let update = loaded_idx
            .rebuild_incremental_with_options(dir.path(), false)
            .unwrap();
        assert_eq!(update.stats.modified_files, 1);
        assert_eq!(update.stats.reused_files, 1);

        update.index.save(&index_path).unwrap();
        MmapIndex::save_from_trigram_index_anchored(
            &update.index,
            &anchored_dir,
            mmap_path.file_name().unwrap(),
        )
        .unwrap();

        let reloaded_idx = TrigramIndex::load(&index_path).unwrap();
        let reloaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
        assert!(reloaded_idx.staleness_reason(false).is_none());
        assert!(reloaded_mmap.staleness_reason(false).is_none());

        let bravo_idx = reloaded_idx.search("bravo", false, true).unwrap();
        assert_eq!(bravo_idx.len(), 1);
        assert!(bravo_idx[0].file.ends_with("big.txt"));

        let (bravo_mmap, _) = reloaded_mmap
            .search_with_binary_matches("bravo", false, true)
            .unwrap();
        assert_eq!(bravo_mmap.len(), 1);
        assert!(bravo_mmap[0].file.ends_with("big.txt"));

        assert!(reloaded_idx
            .search("alpha", false, true)
            .unwrap()
            .is_empty());
        let (alpha_mmap, _) = reloaded_mmap
            .search_with_binary_matches("alpha", false, true)
            .unwrap();
        assert!(alpha_mmap.is_empty());
    }
}

#[test]
fn test_c3_f1_simultaneous_normal_edit_and_metadata_preserving_swap() {
    let dir = tempdir().unwrap();
    let a_path = dir.path().join("a.txt");
    let b_path = dir.path().join("b.txt");
    let c_path = dir.path().join("c.txt");
    fs::write(&a_path, "alpha\n").unwrap();
    fs::write(&b_path, "beta_old\n").unwrap();
    fs::write(&c_path, "gamma\n").unwrap();
    let orig_mtime_a = fs::metadata(&a_path).unwrap().modified().unwrap();

    let idx = TrigramIndex::build(dir.path()).unwrap();

    // Mutate b.txt normally and swap a.txt preserving mtime & size
    std::thread::sleep(std::time::Duration::from_millis(50));
    fs::write(&b_path, "beta_updated_longer\n").unwrap();
    fs::write(&a_path, "bravo\n").unwrap();
    set_modified_time(&a_path, orig_mtime_a);

    let update = idx
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap();
    assert_eq!(update.stats.modified_files, 2);
    assert_eq!(update.stats.reused_files, 1);

    let bravo = update.index.search("bravo", false, true).unwrap();
    assert_eq!(bravo.len(), 1);
    assert!(bravo[0].file.ends_with("a.txt"));

    let beta_new = update
        .index
        .search("beta_updated_longer", false, true)
        .unwrap();
    assert_eq!(beta_new.len(), 1);
    assert!(beta_new[0].file.ends_with("b.txt"));

    assert!(update
        .index
        .search("alpha", false, true)
        .unwrap()
        .is_empty());
    assert!(update
        .index
        .search("beta_old", false, true)
        .unwrap()
        .is_empty());

    let gamma = update.index.search("gamma", false, true).unwrap();
    assert_eq!(gamma.len(), 1);
    assert!(gamma[0].file.ends_with("c.txt"));
}

#[test]
fn test_c3_f1_unchanged_index_remains_fresh_control() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("a.txt"), "alpha\n").unwrap();
    fs::write(dir.path().join("keep.txt"), "steady\n").unwrap();

    let index_path = dir.path().join(".tg_index");
    let idx = TrigramIndex::build(dir.path()).unwrap();
    idx.save(&index_path).unwrap();

    let reloaded = TrigramIndex::load(&index_path).unwrap();
    assert!(reloaded.staleness_reason(false).is_none());
    assert_eq!(reloaded.search("alpha", false, true).unwrap().len(), 1);
    assert_eq!(reloaded.search("steady", false, true).unwrap().len(), 1);
}

#[test]
fn test_c3_f1_corrupt_oversized_sampled_count_fails_closed() {
    let dir = tempdir().unwrap();
    fs::create_dir(dir.path().join("sub")).unwrap();
    fs::write(dir.path().join("sub").join("a.txt"), "hello world\n").unwrap();

    let idx = TrigramIndex::build(dir.path()).unwrap();
    let mut data = bincode_serialize(&idx).unwrap();
    assert!(bincode_deserialize(&data).is_ok());

    let len = data.len();
    assert!(len >= 4);
    let oversized = (TREE_FINGERPRINT_TOP_LEVEL_CAP as u32) + 1;
    data[len - 4..].copy_from_slice(&oversized.to_le_bytes());

    let err = bincode_deserialize(&data).unwrap_err();
    let msg = format!("{err:#}");
    assert!(
        msg.contains("sampled"),
        "expected oversized sampled count error, got: {msg}"
    );
}

#[test]
fn test_c3_f2_staleness_detects_newly_ignored_nested_file_in_memory_and_mmap() {
    let dir = tempdir().unwrap();
    let ignore_path = dir.path().join(".ignore");
    let src_dir = dir.path().join("src");
    fs::create_dir(&src_dir).unwrap();
    let a_path = src_dir.join("a.txt");
    let keep_path = src_dir.join("keep.txt");
    fs::write(&ignore_path, "").unwrap();
    fs::write(&a_path, "needle_value\n").unwrap();
    fs::write(&keep_path, "other_value\n").unwrap();

    let index_path = dir.path().join(".tg_index");
    let mmap_path = mmap_index_path(&index_path);
    let idx = TrigramIndex::build(dir.path()).unwrap();
    idx.save(&index_path).unwrap();
    let anchored_dir = ensure_dir_anchored(dir.path()).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &idx,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();

    // Newly exclude src/a.txt via .ignore while leaving src/a.txt untouched on disk.
    fs::write(&ignore_path, "src/a.txt\n").unwrap();

    let loaded_idx = TrigramIndex::load(&index_path).unwrap();
    let loaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
    let idx_reason = loaded_idx
        .staleness_reason(false)
        .expect("in-memory index must detect newly ignored nested file");
    assert!(
        idx_reason.contains("no longer eligible"),
        "unexpected in-memory staleness reason: {idx_reason}"
    );
    let mmap_reason = loaded_mmap
        .staleness_reason(false)
        .expect("mmap index must detect newly ignored nested file");
    assert!(
        mmap_reason.contains("no longer eligible"),
        "unexpected mmap staleness reason: {mmap_reason}"
    );

    let update = loaded_idx
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap();
    assert_eq!(update.stats.deleted_files, 1);
    update.index.save(&index_path).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &update.index,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();

    let reloaded_idx = TrigramIndex::load(&index_path).unwrap();
    let reloaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
    assert!(reloaded_idx.staleness_reason(false).is_none());
    assert!(reloaded_mmap.staleness_reason(false).is_none());

    assert!(reloaded_idx
        .search("needle_value", false, true)
        .unwrap()
        .is_empty());
    let (needle_mmap, _) = reloaded_mmap
        .search_with_binary_matches("needle_value", false, true)
        .unwrap();
    assert!(needle_mmap.is_empty());

    let keep_idx = reloaded_idx.search("other_value", false, true).unwrap();
    assert_eq!(keep_idx.len(), 1);
    assert!(keep_idx[0].file.ends_with("keep.txt"));
    let (keep_mmap, _) = reloaded_mmap
        .search_with_binary_matches("other_value", false, true)
        .unwrap();
    assert_eq!(keep_mmap.len(), 1);
    assert!(keep_mmap[0].file.ends_with("keep.txt"));

    // Clearing .ignore restores eligibility -> stale ("new file") and rebuild restores matches.
    fs::write(&ignore_path, "").unwrap();
    let idx_readd_reason = reloaded_idx
        .staleness_reason(false)
        .expect("in-memory index must detect un-ignored file");
    assert!(
        idx_readd_reason.contains("new file"),
        "unexpected in-memory un-ignore reason: {idx_readd_reason}"
    );
    let mmap_readd_reason = reloaded_mmap
        .staleness_reason(false)
        .expect("mmap index must detect un-ignored file");
    assert!(
        mmap_readd_reason.contains("new file"),
        "unexpected mmap un-ignore reason: {mmap_readd_reason}"
    );

    let restored = reloaded_idx
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap();
    assert_eq!(restored.stats.added_files, 1);
    restored.index.save(&index_path).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &restored.index,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();

    let final_idx = TrigramIndex::load(&index_path).unwrap();
    let final_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
    let restored_idx = final_idx.search("needle_value", false, true).unwrap();
    assert_eq!(restored_idx.len(), 1);
    assert!(restored_idx[0].file.ends_with("a.txt"));
    let (restored_mmap, _) = final_mmap
        .search_with_binary_matches("needle_value", false, true)
        .unwrap();
    assert_eq!(restored_mmap.len(), 1);
    assert!(restored_mmap[0].file.ends_with("a.txt"));
}

#[test]
fn test_c3_f2_no_ignore_index_remains_fresh_after_ignore_rule_added() {
    let dir = tempdir().unwrap();
    let ignore_path = dir.path().join(".ignore");
    let src_dir = dir.path().join("src");
    fs::create_dir(&src_dir).unwrap();
    fs::write(&ignore_path, "").unwrap();
    fs::write(src_dir.join("a.txt"), "needle_value\n").unwrap();
    fs::write(src_dir.join("keep.txt"), "other_value\n").unwrap();

    let index_path = dir.path().join(".tg_index");
    let mmap_path = mmap_index_path(&index_path);
    let idx = TrigramIndex::build_with_options(dir.path(), true).unwrap();
    idx.save(&index_path).unwrap();
    let anchored_dir = ensure_dir_anchored(dir.path()).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &idx,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();

    fs::write(&ignore_path, "src/a.txt\n").unwrap();

    let loaded_idx = TrigramIndex::load(&index_path).unwrap();
    let loaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
    assert!(
        loaded_idx.staleness_reason(true).is_none(),
        "no_ignore=true in-memory index must stay fresh when .ignore rule is added"
    );
    assert!(
        loaded_mmap.staleness_reason(true).is_none(),
        "no_ignore=true mmap index must stay fresh when .ignore rule is added"
    );

    let matches_idx = loaded_idx.search("needle_value", false, true).unwrap();
    assert_eq!(matches_idx.len(), 1);
    assert!(matches_idx[0].file.ends_with("a.txt"));
    let (matches_mmap, _) = loaded_mmap
        .search_with_binary_matches("needle_value", false, true)
        .unwrap();
    assert_eq!(matches_mmap.len(), 1);
    assert!(matches_mmap[0].file.ends_with("a.txt"));
}

#[test]
fn test_c3_f25_indexed_search_matches_lossy_utf8_identically_to_full_scan() {
    let dir = tempdir().unwrap();
    let bad_path = dir.path().join("bad.txt");
    let literal_fffd_path = dir.path().join("literal_fffd.txt");
    let clean_path = dir.path().join("clean.txt");
    fs::write(&bad_path, b"a\xffb\n").unwrap();
    fs::write(&literal_fffd_path, "a\u{FFFD}b\n".as_bytes()).unwrap();
    fs::write(&clean_path, b"a_clean_b\n").unwrap();

    let canonical_dir = fs::canonicalize(dir.path()).unwrap();
    let mut scan_files = vec![
        canonical_dir.join("bad.txt"),
        canonical_dir.join("clean.txt"),
        canonical_dir.join("literal_fffd.txt"),
    ];
    scan_files.sort();

    let index_path = dir.path().join(".tg_index");
    let mmap_path = mmap_index_path(&index_path);
    let idx = TrigramIndex::build(dir.path()).unwrap();
    idx.save(&index_path).unwrap();
    let anchored_dir = ensure_dir_anchored(dir.path()).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &idx,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();
    let mmap_idx = MmapIndex::open_confined(&mmap_path).unwrap();

    let collect_full_scan = |pattern: &str, ignore_case: bool, fixed_strings: bool| {
        let matcher = query::SearchMatcher::new(pattern, ignore_case, fixed_strings).unwrap();
        let binary_matcher =
            crate::native_search::index_binary_matcher(pattern, ignore_case, fixed_strings);
        let mut expected = Vec::new();
        for path in &scan_files {
            let (file_matches, _) =
                query::collect_matches(path, None, false, &matcher, &binary_matcher).unwrap();
            for m in file_matches {
                expected.push((m.file, m.line, m.text));
            }
        }
        expected.sort();
        expected
    };

    for (ignore_case, fixed_strings) in [(false, true), (true, true), (false, false), (true, false)]
    {
        let expected = collect_full_scan("a\u{FFFD}b", ignore_case, fixed_strings);
        assert_eq!(expected.len(), 2);
        assert!(expected.iter().any(|(f, _, _)| f.ends_with("bad.txt")));
        assert!(expected
            .iter()
            .any(|(f, _, _)| f.ends_with("literal_fffd.txt")));
        assert!(!expected.iter().any(|(f, _, _)| f.ends_with("clean.txt")));

        let mut actual_idx: Vec<_> = idx
            .search("a\u{FFFD}b", ignore_case, fixed_strings)
            .unwrap()
            .into_iter()
            .map(|m| (m.file, m.line, m.text))
            .collect();
        actual_idx.sort();
        assert_eq!(
            actual_idx, expected,
            "TrigramIndex mismatch for ignore_case={ignore_case}, fixed_strings={fixed_strings}"
        );

        let (mmap_matches, _) = mmap_idx
            .search_with_binary_matches("a\u{FFFD}b", ignore_case, fixed_strings)
            .unwrap();
        let mut actual_mmap: Vec<_> = mmap_matches
            .into_iter()
            .map(|m| (m.file, m.line, m.text))
            .collect();
        actual_mmap.sort();
        assert_eq!(
            actual_mmap, expected,
            "MmapIndex mismatch for ignore_case={ignore_case}, fixed_strings={fixed_strings}"
        );
    }

    // Positive control: valid ASCII literal matches only clean.txt.
    let expected_clean = collect_full_scan("a_clean_b", false, true);
    assert_eq!(expected_clean.len(), 1);
    assert!(expected_clean[0].0.ends_with("clean.txt"));

    let actual_clean_idx: Vec<_> = idx
        .search("a_clean_b", false, true)
        .unwrap()
        .into_iter()
        .map(|m| (m.file, m.line, m.text))
        .collect();
    assert_eq!(actual_clean_idx, expected_clean);

    let (clean_mmap, _) = mmap_idx
        .search_with_binary_matches("a_clean_b", false, true)
        .unwrap();
    let actual_clean_mmap: Vec<_> = clean_mmap
        .into_iter()
        .map(|m| (m.file, m.line, m.text))
        .collect();
    assert_eq!(actual_clean_mmap, expected_clean);
}

#[test]
fn test_c3_f1_top32_shift_invalidates_swapped_32nd_file() {
    let dir = tempdir().unwrap();
    for i in 0..32 {
        let name = format!("b{i:02}.txt");
        let content = if i == 31 { "oldtoken\n" } else { "filler00\n" };
        fs::write(dir.path().join(name), content).unwrap();
    }
    let idx = TrigramIndex::build(dir.path()).unwrap();
    let b31 = dir.path().join("b31.txt");
    let orig_mtime = fs::metadata(&b31).unwrap().modified().unwrap();
    fs::write(&b31, "newtoken\n").unwrap();
    set_modified_time(&b31, orig_mtime);
    // Adding a.txt pushes b31.txt from position 32 to unsampled position 33.
    fs::write(dir.path().join("a.txt"), "added000\n").unwrap();

    let updated = idx
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap()
        .index;
    let matches = updated.search("newtoken", false, true).unwrap();
    assert_eq!(
        matches.len(),
        1,
        "swapped 32nd file shifted out of top-32 must be re-extracted"
    );
    assert!(matches[0].file.ends_with("b31.txt"));
    assert!(updated.search("oldtoken", false, true).unwrap().is_empty());
}

#[test]
fn test_c3_f1_build_captures_fingerprint_before_extraction() {
    let dir = tempdir().unwrap();
    let target = dir.path().join("a.txt");
    fs::write(&target, "oldtoken\n").unwrap();
    let orig_mtime = fs::metadata(&target).unwrap().modified().unwrap();

    let idx =
        TrigramIndex::build_with_operations(dir.path(), false, collect_file_entries, |path| {
            let hits = extract_file_trigrams(path)?;
            if path.file_name().and_then(|n| n.to_str()) == Some("a.txt") {
                fs::write(path, "newtoken\n")?;
                set_modified_time(path, orig_mtime);
            }
            Ok(hits)
        })
        .unwrap();

    // Fingerprint captured before extraction matches the extracted oldtoken postings, so
    // disk's post-extraction newtoken swap MUST be detected as stale instead of fresh!
    assert!(
        idx.staleness_reason(false).is_some(),
        "index built before mid-extraction swap must report stale against post-swap disk"
    );
    let rebuilt = idx
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap()
        .index;
    assert_eq!(rebuilt.search("newtoken", false, true).unwrap().len(), 1);
    assert!(rebuilt.staleness_reason(false).is_none());
}

#[test]
fn test_c3_f1_build_binds_fingerprint_to_extracted_bytes_under_aba_swap() {
    let dir = tempdir().unwrap();
    let target = dir.path().join("a.txt");
    fs::write(&target, "oldtoken\n").unwrap();
    let orig_mtime = fs::metadata(&target).unwrap().modified().unwrap();

    let idx =
        TrigramIndex::build_with_operations(dir.path(), false, collect_file_entries, |path| {
            if path.file_name().and_then(|n| n.to_str()) == Some("a.txt") {
                fs::write(path, "newtoken\n")?;
                set_modified_time(path, orig_mtime);
                let extracted = extract_file_trigrams(path)?;
                fs::write(path, "oldtoken\n")?;
                set_modified_time(path, orig_mtime);
                return Ok(extracted);
            }
            extract_file_trigrams(path)
        })
        .unwrap();

    // Extracted postings hold `newtoken`; disk was restored to `oldtoken` with identical mtime.
    // Because the fingerprint is derived from the exact extracted bytes, staleness MUST detect it!
    assert!(
        idx.staleness_reason(false).is_some(),
        "ABA swap during extraction must be detected as stale against restored disk bytes"
    );
    let rebuilt = idx
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap()
        .index;
    assert_eq!(rebuilt.search("oldtoken", false, true).unwrap().len(), 1);
    assert!(rebuilt.search("newtoken", false, true).unwrap().is_empty());
    assert!(rebuilt.staleness_reason(false).is_none());
}

#[test]
fn test_c3_f1_incremental_rebuild_binds_fingerprint_to_extracted_bytes_under_aba_swap() {
    let dir = tempdir().unwrap();
    let target = dir.path().join("a.txt");
    fs::write(&target, "initval1\n").unwrap();
    let orig_mtime = fs::metadata(&target).unwrap().modified().unwrap();
    let initial = TrigramIndex::build(dir.path()).unwrap();

    // Mutate disk to trigger incremental re-extraction of `a.txt`, then perform an ABA swap
    // during extraction so extracted postings hold `tempval2` while disk is restored to `finalvl3`.
    fs::write(&target, "finalvl3\n").unwrap();
    set_modified_time(&target, orig_mtime);

    let updated = initial
        .rebuild_incremental_with_operations(dir.path(), false, collect_file_entries, |path| {
            if path.file_name().and_then(|n| n.to_str()) == Some("a.txt") {
                fs::write(path, "tempval2\n")?;
                set_modified_time(path, orig_mtime);
                let extracted = extract_file_trigrams(path)?;
                fs::write(path, "finalvl3\n")?;
                set_modified_time(path, orig_mtime);
                return Ok(extracted);
            }
            extract_file_trigrams(path)
        })
        .unwrap()
        .index;

    assert!(
        updated.staleness_reason(false).is_some(),
        "incremental ABA swap during extraction must be detected as stale against disk bytes"
    );
    let healed = updated
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap()
        .index;
    assert_eq!(healed.search("finalvl3", false, true).unwrap().len(), 1);
    assert!(healed.search("tempval2", false, true).unwrap().is_empty());
    assert!(healed.staleness_reason(false).is_none());
}

#[test]
fn test_c3_f1_file_rooted_index_fingerprints_and_invalidates_metadata_preserving_swap() {
    let dir = tempdir().unwrap();
    let target = dir.path().join("single.txt");
    fs::write(&target, "alpha_one\n").unwrap();
    let orig_mtime = fs::metadata(&target).unwrap().modified().unwrap();

    let index_path = dir.path().join(".tg_index");
    let mmap_path = mmap_index_path(&index_path);
    let idx = TrigramIndex::build(&target).unwrap();
    assert_eq!(idx.sampled_file_hashes.len(), 1);
    assert!(idx.sampled_file_hashes.contains_key(Path::new("")));
    idx.save(&index_path).unwrap();
    let anchored_dir = ensure_dir_anchored(dir.path()).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &idx,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();

    // Same-size, restored-mtime content swap on the directly indexed single file.
    fs::write(&target, "bravo_two\n").unwrap();
    set_modified_time(&target, orig_mtime);

    let loaded_idx = TrigramIndex::load(&index_path).unwrap();
    let loaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
    assert!(
        loaded_idx.staleness_reason(false).is_some(),
        "file-rooted TrigramIndex must detect metadata-preserving swap"
    );
    assert!(
        loaded_mmap.staleness_reason(false).is_some(),
        "file-rooted MmapIndex must detect metadata-preserving swap"
    );

    let rebuilt = loaded_idx
        .rebuild_incremental_with_options(&target, false)
        .unwrap();
    assert_eq!(rebuilt.stats.modified_files, 1);
    assert_eq!(
        rebuilt
            .index
            .search("bravo_two", false, true)
            .unwrap()
            .len(),
        1
    );
    assert!(rebuilt
        .index
        .search("alpha_one", false, true)
        .unwrap()
        .is_empty());
    assert!(rebuilt.index.staleness_reason(false).is_none());
}

#[test]
fn test_c3_f1_oversized_file_shrinking_before_stream_extracts_postings() {
    let dir = tempdir().unwrap();
    let big_meta_source = dir.path().join("oversized.bin");
    {
        let file = fs::File::create(&big_meta_source).unwrap();
        file.set_len(MAX_INDEXED_FILE_BYTES + 1024).unwrap();
    }
    let big_meta = fs::metadata(&big_meta_source).unwrap();
    fs::remove_file(&big_meta_source).unwrap();

    let small_target = dir.path().join("shrunk.txt");
    fs::write(&small_target, "shrunk_needle\n").unwrap();

    // Simulate a file whose pre-read metadata reported > MAX_INDEXED_FILE_BYTES but
    // shrank to a small file before streaming: extraction must populate postings so
    // `size <= MAX_INDEXED_FILE_BYTES` never coexists with missing postings.
    let idx =
        TrigramIndex::build_with_operations(dir.path(), false, collect_file_entries, |path| {
            extract_file_trigrams_with(
                path,
                |_| Ok(big_meta.clone()),
                |_| unreachable!("oversized metadata branch streams instead of mapping"),
            )
        })
        .unwrap();

    assert_eq!(idx.search("shrunk_needle", false, true).unwrap().len(), 1);
}

#[test]
fn test_c5_f10_nested_metadata_preserving_swap_invalidates_binary_and_mmap() {
    let dir = tempdir().unwrap();
    let nested_dir = dir.path().join("src");
    fs::create_dir_all(&nested_dir).unwrap();
    let target = nested_dir.join("x.txt");
    let keep = nested_dir.join("keep.txt");
    fs::write(&target, "alpha\n").unwrap();
    fs::write(&keep, "steady\n").unwrap();
    let orig_mtime = fs::metadata(&target).unwrap().modified().unwrap();

    let index_path = dir.path().join(".tg_index");
    let mmap_path = mmap_index_path(&index_path);
    let idx = TrigramIndex::build(dir.path()).unwrap();
    idx.save(&index_path).unwrap();
    let anchored_dir = ensure_dir_anchored(dir.path()).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &idx,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();

    // Same-size, restored-mtime replacement in a nested directory.
    fs::write(&target, "bravo\n").unwrap();
    set_modified_time(&target, orig_mtime);

    let loaded_idx = TrigramIndex::load(&index_path).unwrap();
    let loaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
    assert!(
        loaded_idx.staleness_reason(false).is_some(),
        "nested same-size/same-mtime replacement must invalidate TrigramIndex"
    );
    assert!(
        loaded_mmap.staleness_reason(false).is_some(),
        "nested same-size/same-mtime replacement must invalidate MmapIndex"
    );

    let update = loaded_idx
        .rebuild_incremental_with_options(dir.path(), false)
        .unwrap();
    assert_eq!(update.stats.modified_files, 1);
    assert_eq!(update.stats.reused_files, 1);

    update.index.save(&index_path).unwrap();
    MmapIndex::save_from_trigram_index_anchored(
        &update.index,
        &anchored_dir,
        mmap_path.file_name().unwrap(),
    )
    .unwrap();

    let reloaded_idx = TrigramIndex::load(&index_path).unwrap();
    let reloaded_mmap = MmapIndex::open_confined(&mmap_path).unwrap();
    assert!(reloaded_idx.staleness_reason(false).is_none());
    assert!(reloaded_mmap.staleness_reason(false).is_none());

    let bravo_idx = reloaded_idx.search("bravo", false, true).unwrap();
    assert_eq!(bravo_idx.len(), 1);
    assert!(bravo_idx[0].file.ends_with("x.txt"));

    let (bravo_mmap, _) = reloaded_mmap
        .search_with_binary_matches("bravo", false, true)
        .unwrap();
    assert_eq!(bravo_mmap.len(), 1);
    assert!(bravo_mmap[0].file.ends_with("x.txt"));

    assert!(reloaded_idx
        .search("alpha", false, true)
        .unwrap()
        .is_empty());
    let (alpha_mmap, _) = reloaded_mmap
        .search_with_binary_matches("alpha", false, true)
        .unwrap();
    assert!(alpha_mmap.is_empty());
}
