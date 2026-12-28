use anyhow::{bail, Context};
use std::env;
use std::ffi::OsString;
use tensor_grep_rs::flag_overrides::apply_overriding_flag;
use tensor_grep_rs::rg_passthrough::{execute_ripgrep_search, RipgrepSearchArgs};

fn main() -> anyhow::Result<()> {
    tensor_grep_rs::rg_passthrough::reuse_rg_lookup_in_this_process();
    let args = parse_args(env::args_os().skip(1).collect())?;
    if tensor_grep_rs::root_ignore::needs_per_root_gitignore_scoping_for_rg(&args) {
        eprintln!(
            "error: per-root .gitignore outside a git repository cannot be combined with ripgrep passthrough in a single invocation"
        );
        std::process::exit(2);
    }
    let exit_code = execute_ripgrep_search(&args)?;
    if exit_code != 0 {
        std::process::exit(exit_code.max(1));
    }
    Ok(())
}

fn parse_args(tokens: Vec<OsString>) -> anyhow::Result<RipgrepSearchArgs> {
    if tokens.is_empty() {
        bail!("tg-search-fast requires a pattern and path")
    }

    let mut args = RipgrepSearchArgs {
        files: false,
        json: false,
        ignore_case: false,
        fixed_strings: false,
        no_fixed_strings: false,
        invert_match: false,
        no_invert_match: false,
        count: false,
        count_matches: false,
        line_number: false,
        no_line_number: false,
        column: false,
        only_matching: false,
        context: None,
        before_context: None,
        after_context: None,
        max_count: None,
        word_regexp: false,
        smart_case: false,
        globs: Vec::new(),
        ignore: false,
        no_ignore: false,
        no_ignore_dot: false,
        no_ignore_exclude: false,
        no_ignore_files: false,
        no_ignore_global: false,
        no_ignore_parent: false,
        require_git: false,
        hidden: false,
        no_hidden: false,
        follow: false,
        text: false,
        files_with_matches: false,
        files_without_match: false,
        file_types: Vec::new(),
        color: None,
        path_separator: None,
        replace: None,
        vimgrep: false,
        passthru: false,
        no_config: false,
        sort: None,
        sort_reverse: None,
        sort_files: false,
        max_depth: None,
        null: false,
        null_data: false,
        multiline: false,
        no_multiline: false,
        multiline_dotall: false,
        no_multiline_dotall: false,
        patterns: Vec::new(),
        paths: Vec::new(),
        // tg-search-fast requires `positionals.len() >= 2` below (pattern + at least one path)
        // -- the path is always explicit here, never inferred/defaulted.
        path_was_implicit: false,
        no_ignore_vcs: false,
        pcre2: false,
        no_pcre2: false,
        pcre2_unicode: false,
        no_pcre2_unicode: false,
        no_crlf: false,
        no_encoding: false,
        no_mmap: false,
        no_pre: false,
        no_search_zip: false,
        auto_hybrid_regex: false,
        no_auto_hybrid_regex: false,
        unicode: false,
        no_text: false,
        no_binary: false,
        no_follow: false,
        no_glob_case_insensitive: false,
        no_ignore_file_case_insensitive: false,
        ignore_dot: false,
        ignore_exclude: false,
        ignore_files: false,
        ignore_global: false,
        ignore_messages: false,
        ignore_parent: false,
        ignore_vcs: false,
        no_one_file_system: false,
        no_block_buffered: false,
        no_byte_offset: false,
        no_column: false,
        no_context_separator: false,
        no_include_zero: false,
        no_line_buffered: false,
        no_max_columns_preview: false,
        no_trim: false,
        no_json: false,
        messages: false,
        no_stats: false,
        max_filesize: None,
    };

    let mut positionals: Vec<String> = Vec::new();
    let tokens = tokens
        .into_iter()
        .map(|arg| arg.to_string_lossy().to_string())
        .collect::<Vec<_>>();

    let mut index = 0usize;
    while index < tokens.len() {
        let token = &tokens[index];
        match token.as_str() {
            "-i"
            | "--ignore-case"
            | "-S"
            | "--smart-case"
            | "-c"
            | "--count"
            | "--count-matches"
            | "-l"
            | "--files-with-matches"
            | "--files-without-match"
            | "-a"
            | "--text"
            | "--no-text"
            | "--no-binary"
            | "--ignore"
            | "--no-ignore"
            | "--ignore-dot"
            | "--no-ignore-dot"
            | "--ignore-exclude"
            | "--no-ignore-exclude"
            | "--ignore-files"
            | "--no-ignore-files"
            | "--ignore-global"
            | "--no-ignore-global"
            | "--ignore-parent"
            | "--no-ignore-parent"
            | "--ignore-vcs"
            | "--no-json" => {
                apply_overriding_flag(&mut args, token);
            }
            "-F" | "--fixed-strings" => {
                args.fixed_strings = true;
                args.no_fixed_strings = false;
            }
            "--no-fixed-strings" => {
                args.fixed_strings = false;
                args.no_fixed_strings = true;
            }
            "-v" | "--invert-match" => {
                args.invert_match = true;
                args.no_invert_match = false;
            }
            "--no-invert-match" => {
                args.invert_match = false;
                args.no_invert_match = true;
            }
            "-n" | "--line-number" => {
                args.line_number = true;
                args.no_line_number = false;
            }
            "-N" | "--no-line-number" => {
                args.line_number = false;
                args.no_line_number = true;
            }
            "--column" => {
                args.column = true;
                args.no_column = false;
            }
            "-w" | "--word-regexp" => args.word_regexp = true,
            "-0" | "--null" => args.null = true,
            "--null-data" => args.null_data = true,
            "-U" | "--multiline" => {
                args.multiline = true;
                args.no_multiline = false;
            }
            "--no-multiline" => {
                args.multiline = false;
                args.no_multiline = true;
            }
            "--multiline-dotall" => {
                args.multiline_dotall = true;
                args.no_multiline_dotall = false;
            }
            "--no-multiline-dotall" => {
                args.multiline_dotall = false;
                args.no_multiline_dotall = true;
            }
            "--require-git" => args.require_git = true,
            "--no-config" => args.no_config = true,
            "--passthru" => args.passthru = true,
            "--passthrough" => args.passthru = true,
            "--auto-hybrid-regex" => {
                args.auto_hybrid_regex = true;
                args.no_auto_hybrid_regex = false;
            }
            "--no-auto-hybrid-regex" => {
                args.auto_hybrid_regex = false;
                args.no_auto_hybrid_regex = true;
            }
            "--pcre2-unicode" => {
                args.pcre2_unicode = true;
                args.no_pcre2_unicode = false;
            }
            "--no-pcre2-unicode" => {
                args.pcre2_unicode = false;
                args.no_pcre2_unicode = true;
            }
            "--no-crlf" => args.no_crlf = true,
            "--no-encoding" => args.no_encoding = true,
            "--no-mmap" => args.no_mmap = true,
            "--no-pcre2" => args.no_pcre2 = true,
            "--no-pre" => args.no_pre = true,
            "--no-search-zip" => args.no_search_zip = true,
            "--unicode" => args.unicode = true,
            "--no-follow" => {
                args.no_follow = true;
                args.follow = false;
            }
            "--no-glob-case-insensitive" => args.no_glob_case_insensitive = true,
            "--no-ignore-file-case-insensitive" => {
                args.no_ignore_file_case_insensitive = true;
            }
            "--ignore-messages" => args.ignore_messages = true,
            "--no-one-file-system" => args.no_one_file_system = true,
            "--no-block-buffered" => args.no_block_buffered = true,
            "--no-byte-offset" => args.no_byte_offset = true,
            "--no-column" => {
                args.column = false;
                args.no_column = true;
            }
            "--no-context-separator" => args.no_context_separator = true,
            "--no-include-zero" => args.no_include_zero = true,
            "--no-line-buffered" => args.no_line_buffered = true,
            "--no-max-columns-preview" => args.no_max_columns_preview = true,
            "--no-trim" => args.no_trim = true,
            "--no-stats" => args.no_stats = true,
            "--messages" => args.messages = true,
            "--vimgrep" => args.vimgrep = true,
            "--no-hidden" => {
                args.hidden = false;
                args.no_hidden = true;
            }
            "--hidden" | "-." => {
                args.hidden = true;
                args.no_hidden = false;
            }
            "--follow" | "-L" => {
                args.follow = true;
                args.no_follow = false;
            }
            "--path-separator" => {
                index += 1;
                args.path_separator = Some(
                    tokens
                        .get(index)
                        .context("missing value for path-separator")?
                        .clone(),
                );
            }
            _ if token.starts_with("--path-separator=") => {
                let (_, value) = token
                    .split_once('=')
                    .context("invalid path-separator argument shape")?;
                args.path_separator = Some(value.to_string());
            }
            "-C" | "--context" => {
                index += 1;
                let value = tokens
                    .get(index)
                    .context("missing value for context")?
                    .parse::<usize>()
                    .context("invalid context value")?;
                args.context = Some(value);
            }
            "-A" | "--after-context" => {
                index += 1;
                let value = tokens
                    .get(index)
                    .context("missing value for after-context")?
                    .parse::<usize>()
                    .context("invalid after-context value")?;
                args.after_context = Some(value);
            }
            "-B" | "--before-context" => {
                index += 1;
                let value = tokens
                    .get(index)
                    .context("missing value for before-context")?
                    .parse::<usize>()
                    .context("invalid before-context value")?;
                args.before_context = Some(value);
            }
            "-m" | "--max-count" => {
                index += 1;
                let value = tokens
                    .get(index)
                    .context("missing value for max-count")?
                    .parse::<usize>()
                    .context("invalid max-count value")?;
                args.max_count = Some(value);
            }
            "-d" | "--max-depth" | "--maxdepth" => {
                index += 1;
                let value = tokens
                    .get(index)
                    .context("missing value for max-depth")?
                    .parse::<usize>()
                    .context("invalid max-depth value")?;
                args.max_depth = Some(value);
            }
            _ if token.starts_with("--maxdepth=") => {
                let (_, value) = token
                    .split_once('=')
                    .context("invalid maxdepth argument shape")?;
                args.max_depth = Some(value.parse::<usize>().context("invalid maxdepth value")?);
            }
            "-g" | "--glob" => {
                index += 1;
                args.globs
                    .push(tokens.get(index).context("missing value for glob")?.clone());
            }
            "-t" | "--type" => {
                index += 1;
                args.file_types
                    .push(tokens.get(index).context("missing value for type")?.clone());
            }
            "--sort" => {
                index += 1;
                args.sort = Some(tokens.get(index).context("missing value for sort")?.clone());
            }
            "--sortr" => {
                index += 1;
                args.sort_reverse = Some(
                    tokens
                        .get(index)
                        .context("missing value for sortr")?
                        .clone(),
                );
            }
            _ if token.starts_with("--sort=") => {
                let (_, value) = token
                    .split_once('=')
                    .context("invalid sort argument shape")?;
                args.sort = Some(value.to_string());
            }
            _ if token.starts_with("--sortr=") => {
                let (_, value) = token
                    .split_once('=')
                    .context("invalid sortr argument shape")?;
                args.sort_reverse = Some(value.to_string());
            }
            "--sort-files" => args.sort_files = true,
            "--no-sort-files" => args.sort_files = false,
            _ if token.starts_with("--glob=") => {
                let (_, value) = token
                    .split_once('=')
                    .context("invalid glob argument shape")?;
                args.globs.push(value.to_string());
            }
            _ if token.starts_with('-') => bail!("unsupported flag: {token}"),
            _ => positionals.push(token.clone()),
        }
        index += 1;
    }

    if positionals.len() < 2 {
        bail!("tg-search-fast requires a pattern and at least one path");
    }

    args.patterns.push(positionals[0].clone());
    args.paths = positionals[1..].to_vec();
    Ok(args)
}

#[cfg(test)]
mod tests {
    use super::parse_args;
    use std::ffi::OsString;

    fn os(tokens: &[&str]) -> Vec<OsString> {
        tokens.iter().map(OsString::from).collect()
    }

    #[test]
    fn tg_search_fast_toggle_pairs_mutually_clear_opposites() {
        let a = parse_args(os(&[
            "tg-search-fast",
            "--no-fixed-strings",
            "-F",
            "--invert-match",
            "--no-invert-match",
            "--column",
            "--no-column",
            "--no-multiline",
            "-U",
            "--multiline-dotall",
            "--no-multiline-dotall",
            "--no-auto-hybrid-regex",
            "--auto-hybrid-regex",
            "--pcre2-unicode",
            "--no-pcre2-unicode",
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
            "--no-text",
            "-a",
            "--no-follow",
            "-L",
            "pat",
            ".",
        ]))
        .unwrap();
        assert!(a.fixed_strings && !a.no_fixed_strings);
        assert!(!a.invert_match && a.no_invert_match);
        assert!(!a.column && a.no_column);
        assert!(a.multiline && !a.no_multiline);
        assert!(!a.multiline_dotall && a.no_multiline_dotall);
        assert!(a.auto_hybrid_regex && !a.no_auto_hybrid_regex);
        assert!(!a.pcre2_unicode && a.no_pcre2_unicode);
        assert!(a.ignore_dot && !a.no_ignore_dot);
        assert!(a.ignore_exclude && !a.no_ignore_exclude);
        assert!(a.ignore_files && !a.no_ignore_files);
        assert!(a.ignore_global && !a.no_ignore_global);
        assert!(a.ignore_parent && !a.no_ignore_parent);
        assert!(a.text && !a.no_text);
        assert!(a.follow && !a.no_follow);

        let b = parse_args(os(&[
            "tg-search-fast",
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
            "--text",
            "--no-text",
            "--follow",
            "--no-follow",
            "pat",
            ".",
        ]))
        .unwrap();
        assert!(!b.ignore_dot && b.no_ignore_dot);
        assert!(!b.ignore_exclude && b.no_ignore_exclude);
        assert!(!b.ignore_files && b.no_ignore_files);
        assert!(!b.ignore_global && b.no_ignore_global);
        assert!(!b.ignore_parent && b.no_ignore_parent);
        assert!(!b.text && b.no_text);
        assert!(!b.follow && b.no_follow);
    }

    fn parse_flags(flags: &[&str]) -> tensor_grep_rs::rg_passthrough::RipgrepSearchArgs {
        let mut tokens = os(flags);
        tokens.extend(os(&["pat", "."]));
        parse_args(tokens).unwrap()
    }

    #[test]
    fn f06_tg_search_fast_later_ignore_and_text_flags_win() {
        let a = parse_flags(&["--no-ignore", "--ignore-dot"]);
        assert!(!a.no_ignore && !a.no_ignore_dot && a.no_ignore_vcs && a.no_ignore_parent);
        let a = parse_flags(&["--no-ignore-dot", "--ignore"]);
        assert!(a.ignore && !a.no_ignore_dot);
        let a = parse_flags(&["--no-ignore-files", "--ignore"]);
        assert!(
            a.no_ignore_files,
            "rg keeps --no-ignore-files across --ignore"
        );
        let a = parse_flags(&["-a", "--no-binary"]);
        assert!(!a.text && a.no_binary);
        let a = parse_flags(&["--no-binary", "-a"]);
        assert!(a.text && !a.no_binary);
    }

    #[test]
    fn f12_tg_search_fast_later_case_and_output_mode_flags_win() {
        let a = parse_flags(&["-S", "-i"]);
        assert!(a.ignore_case && !a.smart_case);
        let a = parse_flags(&["-i", "-S"]);
        assert!(!a.ignore_case && a.smart_case);
        let a = parse_flags(&["-l", "--files-without-match"]);
        assert!(!a.files_with_matches && a.files_without_match);
        let a = parse_flags(&["--files-without-match", "-l"]);
        assert!(a.files_with_matches && !a.files_without_match);
        let a = parse_flags(&["-l", "-c"]);
        assert!(a.count && !a.files_with_matches);
        let a = parse_flags(&["-c", "-l"]);
        assert!(a.files_with_matches && !a.count);
        let a = parse_flags(&["-c", "--count-matches"]);
        assert!(a.count_matches && !a.count);
    }
}
