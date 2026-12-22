use super::*;

#[test]
fn c16_f01_single_pattern_ndjson_sort_path_disables_parallel_and_sorts() {
    let dir = tempfile::tempdir().unwrap();
    for i in 0..12 {
        fs::write(dir.path().join(format!("f{i:02}.txt")), "needle\n").unwrap();
    }
    let output = Arc::new(Mutex::new(Vec::new()));
    let cfg = NativeSearchConfig {
        pattern: "needle".to_string(),
        paths: vec![dir.path().to_path_buf()],
        ndjson: true,
        sort_by_path: true,
        output_target: NativeOutputTarget::Buffer(Arc::clone(&output)),
        ..NativeSearchConfig::default()
    };
    assert!(!should_use_parallel_walk_search(&cfg));
    assert!(should_use_parallel_walk_search(&NativeSearchConfig {
        sort_by_path: false,
        ..cfg.clone()
    }));
    assert!(should_use_parallel_walk_search(&NativeSearchConfig {
        ndjson: false,
        json: true,
        ..cfg.clone()
    }));

    let stats = run_native_search(cfg).unwrap();
    assert_eq!(stats.total_matches, 12);
    let raw = String::from_utf8(output.lock().unwrap().clone()).unwrap();
    let files: Vec<String> = raw
        .lines()
        .map(|line| {
            serde_json::from_str::<serde_json::Value>(line).unwrap()["file"]
                .as_str()
                .unwrap()
                .to_string()
        })
        .collect();
    assert_eq!(files.len(), 12);
    let mut sorted = files.clone();
    sorted.sort();
    assert_eq!(files, sorted);
}

#[test]
fn c16_f01_ndjson_sort_path_merges_explicit_and_walked_files() {
    let dir = tempfile::tempdir().unwrap();
    let sub = dir.path().join("a_sub");
    fs::create_dir_all(&sub).unwrap();
    let (a_f, zin_f, z_f) = (
        sub.join("a.txt"),
        sub.join("z_in.txt"),
        dir.path().join("z.txt"),
    );
    for f in [&a_f, &zin_f, &z_f] {
        fs::write(f, "needle\n").unwrap();
    }
    let out = Arc::new(Mutex::new(Vec::new()));
    let stats = run_native_search(NativeSearchConfig {
        pattern: "needle".to_string(),
        paths: vec![z_f.clone(), zin_f.clone(), sub],
        ndjson: true,
        sort_by_path: true,
        output_target: NativeOutputTarget::Buffer(Arc::clone(&out)),
        ..NativeSearchConfig::default()
    })
    .unwrap();
    assert_eq!(stats.total_matches, 3);
    let raw = String::from_utf8(out.lock().unwrap().clone()).unwrap();
    let files: Vec<String> = raw
        .lines()
        .map(|l| {
            serde_json::from_str::<serde_json::Value>(l).unwrap()["file"]
                .as_str()
                .unwrap()
                .to_string()
        })
        .collect();
    assert_eq!(
        files,
        vec![a_f, zin_f, z_f]
            .into_iter()
            .map(|p| structured_output_path_str(&p).unwrap())
            .collect::<Vec<_>>()
    );
}

#[test]
fn c16_f05_glob_override_is_symmetric_across_root_order() {
    let dir = tempfile::Builder::new()
        .prefix("tg-c16-f05-")
        .tempdir_in("tests")
        .unwrap();
    let rel_dir = format!(
        "tests/{}",
        dir.path().file_name().unwrap().to_string_lossy()
    );
    let dir_a = dir.path().join("dir_a");
    let dir_b = dir.path().join("dir_b");
    fs::create_dir_all(dir_a.join("sub")).unwrap();
    fs::create_dir_all(dir_b.join("sub")).unwrap();
    fs::write(dir_a.join("sub").join("x.rs"), "needle\n").unwrap();
    fs::write(dir_b.join("sub").join("x.rs"), "needle\n").unwrap();

    let run = |paths: Vec<PathBuf>, glob: &str| {
        let stats = run_native_search(NativeSearchConfig {
            pattern: "needle".to_string(),
            paths,
            glob: vec![glob.to_string()],
            json: true,
            output_target: NativeOutputTarget::Buffer(Arc::new(Mutex::new(Vec::new()))),
            ..NativeSearchConfig::default()
        })
        .unwrap();
        let mut names: Vec<PathBuf> = stats.matches.into_iter().map(|m| m.path).collect();
        names.sort();
        names
    };

    // Anchored glob `sub/*.rs` is cwd-relative (rg parity), not first-root-relative,
    // so both orders agree instead of matching only whichever root comes first.
    let ab_anchored = run(vec![dir_a.clone(), dir_b.clone()], "sub/*.rs");
    let ba_anchored = run(vec![dir_b.clone(), dir_a.clone()], "sub/*.rs");
    assert!(ab_anchored.is_empty());
    assert_eq!(ab_anchored, ba_anchored);

    let pos_glob = format!("{rel_dir}/dir_a/sub/*.rs");
    let ab_pos = run(vec![dir_a.clone(), dir_b.clone()], &pos_glob);
    let ba_pos = run(vec![dir_b.clone(), dir_a.clone()], &pos_glob);
    assert_eq!(ab_pos, vec![dir_a.join("sub").join("x.rs")]);
    assert_eq!(ab_pos, ba_pos);

    let ab_unanchored = run(vec![dir_a.clone(), dir_b.clone()], "**/sub/*.rs");
    let ba_unanchored = run(vec![dir_b, dir_a], "**/sub/*.rs");
    assert_eq!(ab_unanchored.len(), 2);
    assert_eq!(ab_unanchored, ba_unanchored);
}

#[test]
fn c16_f07_plain_and_count_emitters_preserve_raw_path_bytes() {
    let cfg = NativeSearchConfig {
        with_filename: true,
        line_number: true,
        ..NativeSearchConfig::default()
    };
    let mut std_out = Vec::new();
    let mut cnt_out = Vec::new();
    #[cfg(unix)]
    {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;
        let path = Path::new(OsStr::from_bytes(b"bad-\xff-name.txt"));
        append_standard_match_bytes(&mut std_out, &cfg, path, 3, b"hit").unwrap();
        append_count_output_bytes(&mut cnt_out, &cfg, path, 2).unwrap();
        assert_eq!(std_out, b"bad-\xff-name.txt:3:hit\n");
        assert_eq!(cnt_out, b"bad-\xff-name.txt:2\n");
    }
    #[cfg(not(unix))]
    {
        let path = Path::new("sample.txt");
        append_standard_match_bytes(&mut std_out, &cfg, path, 3, b"hit").unwrap();
        append_count_output_bytes(&mut cnt_out, &cfg, path, 2).unwrap();
        assert_eq!(std_out, b"sample.txt:3:hit\n");
        assert_eq!(cnt_out, b"sample.txt:2\n");
    }
}

#[cfg(windows)]
#[test]
fn c17_f01_windows_symlink_root_matches_cwd_anchored_glob() {
    let dir = tempfile::Builder::new()
        .prefix("tg-c17-f01-")
        .tempdir_in("tests")
        .unwrap();
    let rel_dir = format!(
        "tests/{}",
        dir.path().file_name().unwrap().to_string_lossy()
    );
    let dir_a = dir.path().join("dir_a");
    let link = dir.path().join("dir_link");
    let sub = dir_a.join("sub");
    fs::create_dir_all(&sub).unwrap();
    let target_file = sub.join("x.rs");
    fs::write(&target_file, "needle\n").unwrap();
    let dir_a_target = std::env::current_dir().unwrap().join(&dir_a);
    if std::os::windows::fs::symlink_dir(&dir_a_target, &link).is_err() {
        eprintln!("skipping c17_f01 symlink_dir test: links unavailable");
        return;
    }
    assert!(link.join("sub").join("x.rs").is_file());

    let pos_glob = format!("{rel_dir}/dir_a/sub/*.rs");
    for root in [
        link.clone(),
        link.join("."),
        PathBuf::from(format!("{}{}", link.display(), std::path::MAIN_SEPARATOR)),
    ] {
        let pos_stats = run_native_search(NativeSearchConfig {
            pattern: "needle".to_string(),
            paths: vec![root.clone()],
            glob: vec![pos_glob.clone()],
            json: true,
            output_target: NativeOutputTarget::Buffer(Arc::new(Mutex::new(Vec::new()))),
            ..NativeSearchConfig::default()
        })
        .unwrap();
        let pos_paths: Vec<PathBuf> = pos_stats.matches.into_iter().map(|m| m.path).collect();
        let expected_clean = PathBuf::from(crate::clean_windows_extended_path(
            &fs::canonicalize(&target_file).unwrap(),
        ));
        assert_eq!(
            pos_paths,
            vec![expected_clean],
            "positive control for {root:?}"
        );

        let neg_stats = run_native_search(NativeSearchConfig {
            pattern: "needle".to_string(),
            paths: vec![root.clone()],
            glob: vec!["sub/*.rs".to_string()],
            json: true,
            output_target: NativeOutputTarget::Buffer(Arc::new(Mutex::new(Vec::new()))),
            ..NativeSearchConfig::default()
        })
        .unwrap();
        assert!(
            neg_stats.matches.is_empty(),
            "cwd-anchored sub/*.rs must not match from parent cwd for {root:?}"
        );
    }
}
