use super::*;
use clap::{CommandFactory, Parser};
use std::ffi::OsString;
use tensor_grep_rs::rg_passthrough::apply_last_hidden_wins;
use tensor_grep_rs::routing::RoutingDecision;

fn os(tokens: &[&str]) -> Vec<OsString> {
    tokens.iter().map(OsString::from).collect()
}

fn parse_search_with_hidden(tokens: &[&str]) -> SearchArgs {
    let mut args = match CommandCli::try_parse_from(tokens).unwrap().command {
        Commands::Search(args) => args,
        _ => panic!("expected search command"),
    };
    let matches = CommandCli::command().try_get_matches_from(tokens).unwrap();
    if let Some(sub) = matches.subcommand_matches("search") {
        apply_last_hidden_wins(sub, &mut args.hidden, &mut args.no_hidden);
        crate::apply_last_column_wins(sub, &mut args.column, &mut args.no_column);
    }
    args
}

#[test]
fn c16_f01_native_search_config_sets_sort_by_path() {
    let decision = RoutingDecision::native_cpu_json(false);
    let sort_path =
        parse_search_with_hidden(&["tg", "search", "--ndjson", "--sort", "path", "n", "."]);
    assert!(
        native_search_config_for_command(&sort_path, "n", &[".".to_string()], false, decision)
            .sort_by_path
    );
    let sort_files =
        parse_search_with_hidden(&["tg", "search", "--ndjson", "--sort-files", "n", "."]);
    assert!(
        native_search_config_for_command(&sort_files, "n", &[".".to_string()], false, decision)
            .sort_by_path
    );
    let plain = parse_search_with_hidden(&["tg", "search", "--ndjson", "n", "."]);
    assert!(
        !native_search_config_for_command(&plain, "n", &[".".to_string()], false, decision)
            .sort_by_path
    );
}

#[test]
fn c16_f02_native_structured_refuses_column_unless_negated_or_rg_format() {
    for tokens in [
        ["tg", "search", "--json", "--column", "n", "."].as_slice(),
        ["tg", "search", "--ndjson", "--column", "n", "."].as_slice(),
        [
            "tg",
            "search",
            "--json",
            "--no-column",
            "--column",
            "n",
            ".",
        ]
        .as_slice(),
        [
            "tg",
            "search",
            "--ndjson",
            "--no-column",
            "--column",
            "n",
            ".",
        ]
        .as_slice(),
    ] {
        let parsed = parse_search_with_hidden(tokens);
        assert!(parsed.column && !parsed.no_column, "for {tokens:?}");
        assert_eq!(
            native_structured_dropped_search_flags(&parsed),
            vec!["--column"],
            "expected refusal for {tokens:?}"
        );
    }
    for tokens in [
        ["tg", "search", "--json", "--no-column", "n", "."].as_slice(),
        [
            "tg",
            "search",
            "--json",
            "--column",
            "--no-column",
            "n",
            ".",
        ]
        .as_slice(),
        [
            "tg",
            "search",
            "--ndjson",
            "--column",
            "--no-column",
            "n",
            ".",
        ]
        .as_slice(),
    ] {
        let parsed = parse_search_with_hidden(tokens);
        assert!(!parsed.column && parsed.no_column, "for {tokens:?}");
        assert!(
            native_structured_dropped_search_flags(&parsed).is_empty(),
            "expected acceptance for {tokens:?}"
        );
    }
    let rg_col = parse_search_with_hidden(&[
        "tg",
        "search",
        "--format",
        "rg",
        "--json",
        "--no-column",
        "--column",
        "n",
        ".",
    ]);
    assert!(rg_col.column && !rg_col.no_column);
    assert!(search_requires_ripgrep_passthrough(&rg_col));
    assert!(native_structured_dropped_search_flags(&rg_col).is_empty());
}

#[test]
fn c16_f03_last_hidden_wins_and_mappers_honor_no_hidden() {
    let h_then_nh =
        parse_search_with_hidden(&["tg", "search", "--hidden", "--no-hidden", "n", "."]);
    assert!(!h_then_nh.hidden && h_then_nh.no_hidden);
    let nh_then_h =
        parse_search_with_hidden(&["tg", "search", "--no-hidden", "--hidden", "n", "."]);
    assert!(nh_then_h.hidden && !nh_then_h.no_hidden);
    let only_h = parse_search_with_hidden(&["tg", "search", "--hidden", "n", "."]);
    assert!(only_h.hidden && !only_h.no_hidden);
    let only_nh = parse_search_with_hidden(&["tg", "search", "--no-hidden", "n", "."]);
    assert!(!only_nh.hidden && only_nh.no_hidden);
    let neither = parse_search_with_hidden(&["tg", "search", "n", "."]);
    assert!(!neither.hidden && !neither.no_hidden);

    // Direct mapper defense when both booleans arrive set without post-parse normalization.
    let mut raw_both =
        match CommandCli::try_parse_from(["tg", "search", "--hidden", "--no-hidden", "n", "."])
            .unwrap()
            .command
        {
            Commands::Search(args) => args,
            _ => panic!("expected search command"),
        };
    raw_both.hidden = true;
    raw_both.no_hidden = true;
    let req = resolve_search_request(&raw_both).unwrap();
    let rg_args = command_ripgrep_args(&raw_both, &req);
    assert!(!rg_args.hidden && rg_args.no_hidden);
    let native_cfg = native_search_config_for_command(
        &raw_both,
        "n",
        &req.paths,
        req.path_was_implicit,
        RoutingDecision::native_cpu_json(false),
    );
    assert!(!native_cfg.hidden);
}

#[test]
fn c16_f09_early_rg_format_guards_use_last_wins() {
    assert_eq!(
        json_aggregate_render_flag_conflicts(&os(&[
            "tg",
            "search",
            "--format",
            "rg",
            "--format",
            "json",
            "--json",
            "--heading",
            "n",
            "."
        ])),
        vec!["--heading"]
    );
    assert!(json_aggregate_render_flag_conflicts(&os(&[
        "tg",
        "search",
        "--format",
        "json",
        "--format",
        "rg",
        "--json",
        "--heading",
        "n",
        "."
    ]))
    .is_empty());
    assert!(search_format_python_passthrough_args(&os(&[
        "tg", "search", "--format", "rg", "--format", "json", "n", "."
    ]))
    .is_some());
    assert!(search_format_python_passthrough_args(&os(&[
        "tg", "search", "--format", "json", "--format", "rg", "n", "."
    ]))
    .is_none());
    assert!(search_format_python_passthrough_args(&os(&["tg", "search", "n", "."])).is_none());

    // Full native front-door and Clap parser must accept repeated --format with last-wins semantics.
    let (_, explicit_rg) =
        crate::cli_app::plain_text::parse_default_search_frontdoor_args_with_metadata(&os(&[
            "tg", "search", "--format", "json", "--format", "rg", "n", "f.txt",
        ]))
        .expect("repeated --format ending in rg should stay on native front door");
    assert!(explicit_rg);
    let (_, explicit_rg_eq) =
        crate::cli_app::plain_text::parse_default_search_frontdoor_args_with_metadata(&os(&[
            "tg",
            "search",
            "--format=json",
            "--format=rg",
            "--json",
            "n",
            "f.txt",
        ]))
        .expect("repeated --format= ending in rg should stay on native front door");
    assert!(explicit_rg_eq);
    assert!(
        crate::cli_app::plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
            "tg", "search", "--format", "rg", "--format", "json", "n", "f.txt"
        ]))
        .is_none()
    );
    let clap_last_rg = match CommandCli::try_parse_from([
        "tg", "search", "--format", "json", "--format", "rg", "n", "f.txt",
    ])
    .expect("Clap must accept repeated --format with last-wins")
    .command
    {
        Commands::Search(args) => args,
        _ => panic!("expected search command"),
    };
    assert_eq!(clap_last_rg.format.as_deref(), Some("rg"));
}

#[test]
fn c17_f03_search_args_accept_repeated_toggle_pairs_last_wins() {
    let parse = |tokens: &[&str]| match crate::parse_command_cli_with_ignore(&os(tokens)).command {
        Commands::Search(args) => args,
        _ => panic!("expected search command for {tokens:?}"),
    };

    for (tokens, exp_h, exp_nh) in [
        (
            [
                "tg",
                "search",
                "--json",
                "--hidden",
                "--no-hidden",
                "--hidden",
                "n",
                ".",
            ]
            .as_slice(),
            true,
            false,
        ),
        (
            [
                "tg",
                "search",
                "--json",
                "--no-hidden",
                "--hidden",
                "--no-hidden",
                "n",
                ".",
            ]
            .as_slice(),
            false,
            true,
        ),
        (
            ["tg", "search", "--hidden", "--hidden", "n", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "--no-hidden", "--no-hidden", "n", "."].as_slice(),
            false,
            true,
        ),
    ] {
        let parsed = parse(tokens);
        assert_eq!(
            (parsed.hidden, parsed.no_hidden),
            (exp_h, exp_nh),
            "for {tokens:?}"
        );
    }

    for (tokens, exp_c, exp_nc) in [
        (
            [
                "tg",
                "search",
                "--json",
                "--column",
                "--no-column",
                "--column",
                "n",
                ".",
            ]
            .as_slice(),
            true,
            false,
        ),
        (
            [
                "tg",
                "search",
                "--json",
                "--no-column",
                "--column",
                "--no-column",
                "n",
                ".",
            ]
            .as_slice(),
            false,
            true,
        ),
        (
            ["tg", "search", "--column", "--column", "n", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "--no-column", "--no-column", "n", "."].as_slice(),
            false,
            true,
        ),
    ] {
        let parsed = parse(tokens);
        assert_eq!(
            (parsed.column, parsed.no_column),
            (exp_c, exp_nc),
            "for {tokens:?}"
        );
    }

    for (tokens, exp_ni, exp_i) in [
        (
            [
                "tg",
                "search",
                "--json",
                "--no-ignore",
                "--ignore",
                "--no-ignore",
                "n",
                ".",
            ]
            .as_slice(),
            true,
            false,
        ),
        (
            [
                "tg",
                "search",
                "--json",
                "--ignore",
                "--no-ignore",
                "--ignore",
                "n",
                ".",
            ]
            .as_slice(),
            false,
            true,
        ),
        (
            ["tg", "search", "--no-ignore", "--no-ignore", "n", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "--ignore", "--ignore", "n", "."].as_slice(),
            false,
            true,
        ),
    ] {
        let parsed = parse(tokens);
        assert_eq!(
            (parsed.no_ignore, parsed.ignore),
            (exp_ni, exp_i),
            "for {tokens:?}"
        );
    }
}

#[test]
fn c18_f04_toggle_pairs_honor_self_override_and_last_flag_wins() {
    let parse_search = |tokens: &[&str]| -> SearchArgs {
        match crate::parse_command_cli_with_ignore(&os(tokens)).command {
            Commands::Search(args) => args,
            _ => panic!("expected search command"),
        }
    };

    // line_number / no_line_number
    for (tokens, exp_ln, exp_nln) in [
        (
            ["tg", "search", "-n", "-N", "-n", "p", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "-N", "-n", "p", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "-n", "-N", "p", "."].as_slice(),
            false,
            true,
        ),
        (
            ["tg", "search", "-n", "-n", "p", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "-N", "-N", "p", "."].as_slice(),
            false,
            true,
        ),
    ] {
        let parsed = parse_search(tokens);
        assert_eq!(
            (parsed.line_number, parsed.no_line_number),
            (exp_ln, exp_nln),
            "clap path for {tokens:?}"
        );
    }

    // fixed_strings / no_fixed_strings
    for (tokens, exp_fs, exp_nfs) in [
        (
            ["tg", "search", "--no-fixed-strings", "-F", "p", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "-F", "--no-fixed-strings", "p", "."].as_slice(),
            false,
            true,
        ),
        (
            ["tg", "search", "-F", "-F", "p", "."].as_slice(),
            true,
            false,
        ),
    ] {
        let parsed = parse_search(tokens);
        assert_eq!(
            (parsed.fixed_strings, parsed.no_fixed_strings),
            (exp_fs, exp_nfs),
            "clap path for {tokens:?}"
        );
        let req = resolve_search_request(&parsed).unwrap();
        let rg = command_ripgrep_args(&parsed, &req);
        assert_eq!((rg.fixed_strings, rg.no_fixed_strings), (exp_fs, exp_nfs));
        let native = native_search_config_for_command(
            &parsed,
            "p",
            &[".".to_string()],
            false,
            RoutingDecision::native_cpu_json(false),
        );
        assert_eq!(native.fixed_strings, exp_fs);
    }

    // invert_match / no_invert_match
    for (tokens, exp_iv, exp_niv) in [
        (
            ["tg", "search", "--no-invert-match", "-v", "p", "."].as_slice(),
            true,
            false,
        ),
        (
            ["tg", "search", "-v", "--no-invert-match", "p", "."].as_slice(),
            false,
            true,
        ),
        (
            ["tg", "search", "-v", "-v", "p", "."].as_slice(),
            true,
            false,
        ),
    ] {
        let parsed = parse_search(tokens);
        assert_eq!(
            (parsed.invert_match, parsed.no_invert_match),
            (exp_iv, exp_niv),
            "clap path for {tokens:?}"
        );
        let req = resolve_search_request(&parsed).unwrap();
        let rg = command_ripgrep_args(&parsed, &req);
        assert_eq!((rg.invert_match, rg.no_invert_match), (exp_iv, exp_niv));
        let native = native_search_config_for_command(
            &parsed,
            "p",
            &[".".to_string()],
            false,
            RoutingDecision::native_cpu_json(false),
        );
        assert_eq!(native.invert_match, exp_iv);
    }

    // plain_text parser mutual clearing
    let (plain_fs, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--no-fixed-strings",
        "-F",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(plain_fs.fixed_strings && !plain_fs.no_fixed_strings);

    let (plain_iv, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--no-invert-match",
        "-v",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(plain_iv.invert_match && !plain_iv.no_invert_match);
}

#[test]
fn c18_positional_line_number_last_flag_wins() {
    for (tokens, exp_ln, exp_nln) in [
        (["tg", "-N", "-n", "p", "."].as_slice(), true, false),
        (["tg", "-n", "-N", "-n", "p", "."].as_slice(), true, false),
        (["tg", "-n", "-N", "p", "."].as_slice(), false, true),
    ] {
        let cli = crate::parse_positional_cli_with_overrides(&os(tokens));
        assert_eq!(
            (cli.line_number, cli.no_line_number),
            (exp_ln, exp_nln),
            "positional parse for {tokens:?}"
        );
        let rg = positional_ripgrep_args(&cli, "p", &[".".to_string()]);
        assert_eq!((rg.line_number, rg.no_line_number), (exp_ln, exp_nln));
    }
}

#[test]
fn c19_search_requires_ripgrep_passthrough_includes_pcre2_and_max_filesize_and_excludes_ignore() {
    let parse = |tokens: &[&str]| match crate::parse_command_cli_with_ignore(&os(tokens)).command {
        Commands::Search(args) => args,
        _ => panic!("expected search command for {tokens:?}"),
    };

    let pcre2_args = parse(&["tg", "search", "--pcre2", "p", "."]);
    assert!(!search_requires_ripgrep_passthrough(&pcre2_args));

    let max_fs_args = parse(&["tg", "search", "--max-filesize", "1M", "p", "."]);
    assert!(search_requires_ripgrep_passthrough(&max_fs_args));

    let ignore_args = parse(&["tg", "search", "--ignore", "p", "."]);
    assert!(!search_requires_ripgrep_passthrough(&ignore_args));
}

#[test]
fn c19_plain_text_toggle_pairs_clear_opposites() {
    let (ml, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--no-multiline",
        "-U",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(ml.multiline && !ml.no_multiline);

    let (mld, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--multiline-dotall",
        "--no-multiline-dotall",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(!mld.multiline_dotall && mld.no_multiline_dotall);

    let (ah, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--auto-hybrid-regex",
        "--no-auto-hybrid-regex",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(!ah.auto_hybrid_regex && ah.no_auto_hybrid_regex);

    let (pu, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--no-pcre2-unicode",
        "--pcre2-unicode",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(pu.pcre2_unicode && !pu.no_pcre2_unicode);

    let (ig, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--no-ignore-dot",
        "--ignore-dot",
        "--no-ignore-exclude",
        "--ignore-exclude",
        "--no-ignore-files",
        "--ignore-files",
        "--no-ignore-global",
        "--ignore-global",
        "--no-ignore-parent",
        "--ignore-parent",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(ig.ignore_dot && !ig.no_ignore_dot);
    assert!(ig.ignore_exclude && !ig.no_ignore_exclude);
    assert!(ig.ignore_files && !ig.no_ignore_files);
    assert!(ig.ignore_global && !ig.no_ignore_global);
    assert!(ig.ignore_parent && !ig.no_ignore_parent);

    let (no_ig, _) = plain_text::parse_early_ripgrep_args_with_metadata(&os(&[
        "tg",
        "search",
        "--ignore-dot",
        "--no-ignore-dot",
        "--ignore-exclude",
        "--no-ignore-exclude",
        "--ignore-files",
        "--no-ignore-files",
        "--ignore-global",
        "--no-ignore-global",
        "--ignore-parent",
        "--no-ignore-parent",
        "p",
        ".",
    ]))
    .expect("plain_text should parse");
    assert!(!no_ig.ignore_dot && no_ig.no_ignore_dot);
    assert!(!no_ig.ignore_exclude && no_ig.no_ignore_exclude);
    assert!(!no_ig.ignore_files && no_ig.no_ignore_files);
    assert!(!no_ig.ignore_global && no_ig.no_ignore_global);
    assert!(!no_ig.ignore_parent && no_ig.no_ignore_parent);
}

#[cfg(windows)]
#[test]
fn checkpoint_git_reads_do_not_run_the_repository_fsmonitor() {
    use std::process::Command;

    let dir = tempfile::tempdir().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir(&repo).unwrap();
    let git = |args: &[&str]| {
        let status = Command::new("git")
            .args(args)
            .current_dir(&repo)
            .status()
            .unwrap();
        assert!(status.success(), "git {args:?} failed");
    };
    git(&["init", "-q"]);
    std::fs::write(repo.join("a.py"), "x = 1\n").unwrap();
    git(&["add", "a.py"]);

    let slashed = |p: &std::path::Path| p.to_string_lossy().replace('\\', "/");
    let marker = dir.path().join("marker");
    let script = dir.path().join("fsmonitor.sh");
    std::fs::write(
        &script,
        format!("#!/bin/sh\necho ran >> '{}'\n", slashed(&marker)),
    )
    .unwrap();
    git(&["config", "core.fsmonitor", &slashed(&script)]);

    // Positive control: an unhardened read in this repository does run the script.
    git(&["ls-files"]);
    assert!(
        marker.exists(),
        "fixture is inert: git did not run core.fsmonitor"
    );
    std::fs::remove_file(&marker).unwrap();

    let scope = detect_checkpoint_scope(repo.to_str().unwrap()).unwrap();
    let entries = collect_git_checkpoint_entries(&scope.root).unwrap();

    assert_eq!(scope.mode, "git-worktree-snapshot");
    assert_eq!(entries.get("a.py"), Some(&true));
    assert!(!marker.exists(), "checkpoint ran core.fsmonitor");
}

#[test]
fn c20_f07_early_rg_parser_applies_later_flags_over_earlier_ones() {
    let parse = |flags: &[&str]| {
        let tokens = [&["tg", "search"][..], flags, &["needle", "."][..]].concat();
        crate::parse_early_ripgrep_args(&os(&tokens)).unwrap()
    };
    let a = parse(&["--no-ignore-dot", "--ignore"]);
    assert!(a.ignore && !a.no_ignore_dot);
    let a = parse(&["--no-ignore", "--ignore-vcs"]);
    assert!(!a.no_ignore && !a.no_ignore_vcs && a.no_ignore_dot);
}

#[test]
fn c20_f08_short_flag_clusters_holding_p_reach_the_python_door() {
    for cluster in ["-ip", "-pi", "-np", "-Sp", "-wp"] {
        let args = os(&["tg", "search", cluster, "needle", "."]);
        assert!(
            crate::search_format_python_passthrough_args(&args).is_some(),
            "{cluster}"
        );
    }
    // `p` here is the value of `-g`, not the `--pretty` flag.
    let args = os(&["tg", "search", "-gp", "needle", "."]);
    assert!(crate::search_format_python_passthrough_args(&args).is_none());
}

#[test]
fn c20_f09_no_json_after_json_allows_render_flags() {
    let conflicts = |flags: &[&str]| {
        let tokens = [&["tg", "search"][..], flags, &["needle", "."][..]].concat();
        crate::json_aggregate_render_flag_conflicts(&os(&tokens))
    };
    assert!(conflicts(&["--json", "--no-json", "-p"]).is_empty());
    assert_eq!(conflicts(&["--no-json", "--json", "-p"]), vec!["-p"]);
}

#[test]
fn c20_f10_last_output_mode_wins_in_the_clap_parser() {
    // rg 14.1.1: `-l -c` prints counts, `-c -l` prints paths.
    let search = |flags: &[&str]| {
        let tokens = [&["tg", "search"][..], flags, &["needle", "."][..]].concat();
        match crate::parse_command_cli_with_ignore(&os(&tokens)).command {
            Commands::Search(args) => (
                args.count,
                args.count_matches,
                args.files_with_matches,
                args.files_without_match,
            ),
            _ => panic!("expected search command"),
        }
    };
    assert_eq!(search(&["-l", "-c"]), (true, false, false, false));
    assert_eq!(search(&["-c", "-l"]), (false, false, true, false));
    assert_eq!(
        search(&["-c", "--count-matches"]),
        (false, true, false, false)
    );
    assert_eq!(
        search(&["--count-matches", "-c"]),
        (true, false, false, false)
    );
    assert_eq!(
        search(&["-c", "--files-without-match"]),
        (false, false, false, true)
    );
    assert_eq!(search(&["-lc"]), (true, false, false, false));
}

#[test]
fn c20_f11_index_refuses_narrow_no_ignore_flags_even_before_ignore() {
    // Native clap does not apply `--ignore`'s reset to these. Only `--index` reaches clap with
    // them, and it must keep refusing: if it starts honouring one, apply the reset there first.
    for flag in [
        "--no-ignore-dot",
        "--no-ignore-exclude",
        "--no-ignore-files",
        "--no-ignore-global",
        "--no-ignore-parent",
        "--no-ignore-vcs",
    ] {
        let tokens = os(&["tg", "search", "--index", flag, "--ignore", "needle", "."]);
        assert!(crate::parse_early_ripgrep_args(&tokens).is_none(), "{flag}");
        assert!(
            crate::search_format_python_passthrough_args(&tokens).is_none(),
            "{flag}"
        );
        let args = match crate::parse_command_cli_with_ignore(&tokens).command {
            Commands::Search(args) => args,
            _ => panic!("expected search command"),
        };
        let request = crate::resolve_search_request(&args).expect("request resolves");
        assert!(
            crate::index_flag_violations(&args, &request).contains(&flag),
            "{flag}"
        );
    }
}

#[test]
fn c20_f12_early_rg_parser_drops_json_for_a_later_no_json() {
    let tokens = os(&["tg", "search", "--json", "--no-json", "needle", "."]);
    assert!(!crate::parse_early_ripgrep_args(&tokens).unwrap().json);
}

#[test]
fn c20_r2_a_root_door_cluster_of_native_flags_keeps_the_positional_route() {
    let normalized = |flag: &str| {
        crate::normalize_top_level_search_args(&os(&["tg", flag, "needle", "."])).is_some()
    };
    assert!(!normalized("-in"));
    // Python-door letters still route, and so do attached values.
    assert!(normalized("-ip") && normalized("-is") && normalized("-C3"));
}

#[test]
fn c20_r2_json_refuses_render_flags_inside_a_cluster() {
    let conflicts = |cluster: &str| {
        let args = os(&["tg", "search", "--json", cluster, "needle", "."]);
        crate::json_aggregate_render_flag_conflicts(&args)
    };
    assert_eq!(conflicts("-ip"), vec!["-p"]);
    assert_eq!(conflicts("-ib"), vec!["-b"]);
    assert!(conflicts("-gp").is_empty());
}

#[test]
fn c20_r2_repeated_text_and_json_flags_parse() {
    use clap::Parser;
    for flags in [&["-a", "-a"][..], &["--json", "--json"]] {
        let tokens = [&["tg", "search"][..], flags, &["needle", "."]].concat();
        let parsed = CommandCli::try_parse_from(tokens.clone());
        assert!(parsed.is_ok(), "{tokens:?}: {:?}", parsed.err());
    }
    let positional = PositionalCli::try_parse_from(["tg", "--json", "--json", "needle"]);
    assert!(positional.is_ok(), "{:?}", positional.err());
}

#[cfg(windows)]
#[test]
fn a_checkpoint_folder_that_is_not_unicode_is_refused() {
    use std::os::windows::ffi::OsStringExt;

    // git would be given a different name, so nothing about this folder could be checked.
    let folder = OsString::from_wide(&[0x43, 0x3a, 0x5c, 0xd800]);
    let error = super::checkpoint_git::check_git_project(std::path::Path::new(&folder))
        .expect_err("must refuse");

    assert!(error.to_string().contains("not valid Unicode"), "{error}");
}
