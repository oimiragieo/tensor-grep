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
