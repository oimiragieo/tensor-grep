use crate::SearchArgs;
use anyhow::{Context, Result};
use ignore::{WalkBuilder, WalkState};
use std::io::{self, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

pub(crate) fn generated_scan_dir_names(paths: &[String], include_child_dirs: bool) -> Vec<String> {
    tensor_grep_rs::rg_passthrough::generated_scan_dir_names(paths, include_child_dirs)
}

pub(crate) fn format_broad_generated_scan_error(generated_dirs: &[String]) -> String {
    let mut visible_dirs = generated_dirs
        .iter()
        .take(8)
        .cloned()
        .collect::<Vec<_>>()
        .join(", ");
    if generated_dirs.len() > 8 {
        visible_dirs.push_str(", ...");
    }
    format!(
        "Error: broad generated-root scan refused as a safety guard, not a zero-match result: \
path contains generated, cache, \
or dependency directories ({visible_dirs}). Scope the path, add --glob, --type, \
or --max-depth, or pass --allow-broad-generated-scan to opt in.\n\
For bounded output:\n\
tg search --files <path> --hidden --max-depth <N>\n\
For intentional broad scans:\n\
--allow-broad-generated-scan"
    )
}

fn collect_files_paths(args: &SearchArgs) -> Vec<String> {
    let mut paths = Vec::new();
    if let Some(first) = args.pattern.as_ref() {
        paths.push(first.clone());
    }
    paths.extend(args.path.iter().cloned());
    if paths.is_empty() {
        paths.push(".".to_string());
    }
    paths
}

fn write_walked_path(out: &mut Vec<u8>, path: &Path, strip_dot_prefix: bool) {
    let display = if strip_dot_prefix {
        path.strip_prefix(".").unwrap_or(path)
    } else {
        path
    };
    tensor_grep_rs::write_path_bytes(out, display);
}

pub(crate) fn supports_native_files_search(args: &SearchArgs) -> bool {
    args.file_type.is_empty()
        && args.max_filesize.is_none()
        && args.sort.is_none()
        && args.sort_reverse.is_none()
        && !args.sort_files
        && args.path_separator.is_none()
        && !args.index
        && args.gpu_device_ids.is_empty()
        && !args.json
        && !args.ndjson
        && !args.vimgrep
        && !args.count
        && !args.count_matches
        && !args.files_with_matches
        && !args.files_without_match
        && !args.pcre2
        && !args.require_git
        && !args.no_ignore_files
}

fn build_files_walk_builder(args: &SearchArgs, root: &Path, hidden: bool) -> Result<WalkBuilder> {
    let mut builder = WalkBuilder::new(root);
    builder.hidden(!hidden);
    builder.max_depth(args.max_depth);
    builder.follow_links(args.follow);
    builder.threads(0);

    let overrides = tensor_grep_rs::root_ignore::build_glob_overrides(&args.globs)?;

    if args.no_ignore {
        builder.ignore(false);
        builder.git_ignore(false);
        builder.git_global(false);
        builder.git_exclude(false);
        builder.parents(false);
    } else {
        if args.no_ignore_vcs {
            builder.git_ignore(false);
            builder.git_global(false);
            builder.git_exclude(false);
        }
        if args.no_ignore_dot {
            builder.ignore(false);
        }
        if args.no_ignore_exclude {
            builder.git_exclude(false);
        }
        if args.no_ignore_global {
            builder.git_global(false);
        }
        if args.no_ignore_parent {
            builder.parents(false);
        }
        tensor_grep_rs::root_ignore::attach_root_ignore_filter(
            &mut builder,
            root,
            args.no_ignore,
            args.no_ignore_vcs,
            args.no_ignore_dot,
            args.no_ignore_files,
            overrides.clone(),
        );
    }

    if let Some(ov) = overrides {
        builder.overrides(ov);
    }

    Ok(builder)
}

pub(crate) fn run_native_files_search(args: &SearchArgs) -> Result<()> {
    use std::sync::atomic::{AtomicUsize, Ordering};

    let paths = collect_files_paths(args);
    let hidden = args.hidden && !args.no_hidden;
    let bounded = !args.globs.is_empty() || args.max_depth.is_some();
    if !args.allow_broad_generated_scan && !bounded {
        let check_nested = hidden || args.no_ignore || args.no_ignore_files || args.no_ignore_vcs;
        let generated_dirs = generated_scan_dir_names(&paths, check_nested);
        if !generated_dirs.is_empty() {
            eprintln!("{}", format_broad_generated_scan_error(&generated_dirs));
            std::process::exit(2);
        }
    }

    let roots: Vec<PathBuf> = paths.iter().map(PathBuf::from).collect();
    for root in &roots {
        if !root.exists() {
            anyhow::bail!("search path does not exist: {}", root.display());
        }
    }

    let strip_dot_prefix = paths.len() == 1 && paths[0] == ".";

    let terminator = if args.null {
        b"\0".as_slice()
    } else {
        b"\n".as_slice()
    };
    let writer = Mutex::new(BufWriter::new(io::stdout()));
    let write_error: Mutex<Option<io::Error>> = Mutex::new(None);
    let emitted = AtomicUsize::new(0);
    let errors = AtomicUsize::new(0);

    fn record_write_err(slot: &Mutex<Option<io::Error>>, err: io::Error) {
        if let Ok(mut guard) = slot.lock() {
            if guard.is_none() {
                *guard = Some(err);
            }
        }
    }

    struct ThreadBuf<'a> {
        local: Vec<u8>,
        shared: &'a Mutex<BufWriter<io::Stdout>>,
        write_error: &'a Mutex<Option<io::Error>>,
        emitted: &'a AtomicUsize,
        errors: &'a AtomicUsize,
        terminator: &'static [u8],
    }

    impl Drop for ThreadBuf<'_> {
        fn drop(&mut self) {
            if !self.local.is_empty() {
                match self.shared.lock() {
                    Ok(mut guard) => {
                        if let Err(err) = guard.write_all(&self.local) {
                            record_write_err(self.write_error, err);
                        }
                    }
                    Err(_) => record_write_err(
                        self.write_error,
                        io::Error::other("stdout writer mutex poisoned"),
                    ),
                }
            }
        }
    }

    for root in &roots {
        let builder = build_files_walk_builder(args, root, hidden)?;
        builder.build_parallel().run(|| {
            let mut state = ThreadBuf {
                local: Vec::with_capacity(8192),
                shared: &writer,
                write_error: &write_error,
                emitted: &emitted,
                errors: &errors,
                terminator,
            };
            Box::new(move |entry| {
                match entry {
                    Ok(entry) => {
                        if entry.file_type().is_some_and(|ft| ft.is_file()) {
                            write_walked_path(&mut state.local, entry.path(), strip_dot_prefix);
                            state.local.extend_from_slice(state.terminator);
                            state.emitted.fetch_add(1, Ordering::Relaxed);
                            if state.local.len() >= 16384 {
                                match state.shared.lock() {
                                    Ok(mut guard) => {
                                        if let Err(err) = guard.write_all(&state.local) {
                                            record_write_err(state.write_error, err);
                                            state.local.clear();
                                            return WalkState::Quit;
                                        }
                                    }
                                    Err(_) => {
                                        record_write_err(
                                            state.write_error,
                                            io::Error::other("stdout writer mutex poisoned"),
                                        );
                                        state.local.clear();
                                        return WalkState::Quit;
                                    }
                                }
                                state.local.clear();
                            }
                        }
                    }
                    Err(err) => {
                        if state.errors.fetch_add(1, Ordering::Relaxed) < 5 {
                            eprintln!("tg: file walk error: {err}");
                        }
                    }
                }
                WalkState::Continue
            })
        });
    }

    if let Ok(mut err_guard) = write_error.lock() {
        if let Some(err) = err_guard.take() {
            return Err(err.into());
        }
    }
    writer
        .lock()
        .map_err(|_| anyhow::anyhow!("stdout writer mutex poisoned"))?
        .flush()?;
    let total_emitted = emitted.load(Ordering::Relaxed);
    let total_errors = errors.load(Ordering::Relaxed);
    if total_errors > 0 {
        eprintln!("tg: {total_errors} traversal error(s) encountered during --files walk");
    }
    let exit_code = files_search_exit_code(total_emitted, total_errors);
    if exit_code != 0 {
        std::process::exit(exit_code);
    }
    Ok(())
}

fn files_search_exit_code(total_emitted: usize, total_errors: usize) -> i32 {
    if total_errors > 0 {
        2
    } else if total_emitted == 0 {
        1
    } else {
        0
    }
}

#[cfg(test)]
mod tests {
    use super::{files_search_exit_code, supports_native_files_search};
    use crate::{CommandCli, Commands};
    use clap::Parser;

    #[test]
    fn partial_traversal_errors_exit_with_code_two() {
        assert_eq!(files_search_exit_code(5, 1), 2);
        assert_eq!(files_search_exit_code(0, 1), 2);
        assert_eq!(files_search_exit_code(0, 0), 1);
        assert_eq!(files_search_exit_code(5, 0), 0);
    }

    #[test]
    fn max_filesize_is_not_eligible_for_native_files_search() {
        let with_limit =
            CommandCli::try_parse_from(["tg", "search", "--files", "--max-filesize", "10K"])
                .unwrap();
        let Commands::Search(args_with_limit) = with_limit.command else {
            panic!("expected search command");
        };
        assert!(!supports_native_files_search(&args_with_limit));

        let without_limit = CommandCli::try_parse_from(["tg", "search", "--files"]).unwrap();
        let Commands::Search(args_without_limit) = without_limit.command else {
            panic!("expected search command");
        };
        assert!(supports_native_files_search(&args_without_limit));
    }

    #[test]
    fn f07_write_walked_path_strips_dot_prefix_and_preserves_bytes() {
        use std::path::Path;
        let mut out = Vec::new();
        super::write_walked_path(&mut out, Path::new("./src/main.rs"), true);
        assert_eq!(out, b"src/main.rs");

        #[cfg(unix)]
        {
            use std::ffi::OsStr;
            use std::os::unix::ffi::OsStrExt;
            let mut raw = Vec::new();
            let path = Path::new(OsStr::from_bytes(b"./a\xfe.rs"));
            super::write_walked_path(&mut raw, path, true);
            assert_eq!(raw, b"a\xfe.rs");
        }
    }

    #[test]
    fn c18_f03_require_git_and_no_ignore_files_not_eligible_for_native_files_search() {
        for flag in ["--require-git", "--no-ignore-files"] {
            let parsed = CommandCli::try_parse_from(["tg", "search", "--files", flag]).unwrap();
            let Commands::Search(args) = parsed.command else {
                panic!("expected search command");
            };
            assert!(
                !supports_native_files_search(&args),
                "{flag} must not route to native files search"
            );
        }
    }

    #[test]
    fn build_files_walk_builder_glob_whitelist_overrides_root_gitignore() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join(".gitignore"), "keep.txt\nskip.txt\n").unwrap();
        std::fs::write(dir.path().join("keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("skip.txt"), "skip\n").unwrap();

        let parsed =
            CommandCli::try_parse_from(["tg", "search", "--files", "-g", "keep.txt"]).unwrap();
        let Commands::Search(args) = parsed.command else {
            panic!("expected search command");
        };
        let builder = super::build_files_walk_builder(&args, dir.path(), false).unwrap();
        let names: Vec<String> = builder
            .build()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert_eq!(names, vec!["keep.txt".to_string()]);
    }

    #[test]
    fn build_files_walk_builder_honors_nested_glob_whitelist_under_ignored_dir() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("dir")).unwrap();
        std::fs::write(dir.path().join(".gitignore"), "dir/\n").unwrap();
        std::fs::write(dir.path().join("dir/keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("dir/drop.txt"), "drop\n").unwrap();

        let parsed =
            CommandCli::try_parse_from(["tg", "search", "--files", "-g", "**/dir/keep.txt"])
                .unwrap();
        let Commands::Search(args) = parsed.command else {
            panic!("expected search command");
        };
        let builder = super::build_files_walk_builder(&args, dir.path(), false).unwrap();
        let names: Vec<String> = builder
            .build()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert_eq!(names, vec!["keep.txt".to_string()]);
    }

    #[test]
    fn build_files_walk_builder_honors_dot_ignore_reinclusion_under_ignored_dir() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("dir")).unwrap();
        std::fs::write(dir.path().join(".gitignore"), "dir/\n").unwrap();
        std::fs::write(dir.path().join(".ignore"), "!dir/keep.txt\n").unwrap();
        std::fs::write(dir.path().join("dir/keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("dir/drop.txt"), "drop\n").unwrap();

        let parsed = CommandCli::try_parse_from(["tg", "search", "--files"]).unwrap();
        let Commands::Search(args) = parsed.command else {
            panic!("expected search command");
        };
        let builder = super::build_files_walk_builder(&args, dir.path(), false).unwrap();
        let names: Vec<String> = builder
            .build()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert_eq!(names, vec!["keep.txt".to_string()]);
    }
}
