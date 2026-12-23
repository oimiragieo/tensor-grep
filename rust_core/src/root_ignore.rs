use ignore::gitignore::{Gitignore, GitignoreBuilder};
use ignore::WalkBuilder;
use std::path::Path;

pub const ROOT_IGNORE_FILENAMES: [&str; 3] = [".ignore", ".gitignore", ".rgignore"];

/// Builds a per-root `Gitignore` matcher anchored at `root` (so `/anchored.txt` resolves
/// relative to `root`, not `cwd`) without bleeding across sibling roots.
pub fn build_root_ignore_matcher(
    root: &Path,
    no_ignore: bool,
    no_ignore_vcs: bool,
    no_ignore_dot: bool,
    no_ignore_files: bool,
) -> Option<Gitignore> {
    if no_ignore || no_ignore_files {
        return None;
    }
    let mut gi = GitignoreBuilder::new(root);
    let mut has_any = false;
    for ignore_name in ROOT_IGNORE_FILENAMES {
        if ignore_name == ".gitignore" && no_ignore_vcs {
            continue;
        }
        if ignore_name != ".gitignore" && no_ignore_dot {
            continue;
        }
        let ignore_path = root.join(ignore_name);
        if std::fs::symlink_metadata(&ignore_path).is_ok_and(|meta| meta.is_file()) {
            let _ = gi.add(ignore_path);
            has_any = true;
        }
    }
    if !has_any {
        return None;
    }
    gi.build().ok()
}

/// Attaches a per-root ignore filter to `builder` so root-level ignore files are scoped to
/// `root` and anchored at `root` rather than `cwd`.
pub fn attach_root_ignore_filter(
    builder: &mut WalkBuilder,
    root: &Path,
    no_ignore: bool,
    no_ignore_vcs: bool,
    no_ignore_dot: bool,
    no_ignore_files: bool,
) {
    if let Some(matcher) = build_root_ignore_matcher(
        root,
        no_ignore,
        no_ignore_vcs,
        no_ignore_dot,
        no_ignore_files,
    ) {
        builder.filter_entry(move |entry| {
            if entry.depth() == 0 {
                return true;
            }
            let is_dir = entry.file_type().is_some_and(|ft| ft.is_dir());
            !matcher
                .matched_path_or_any_parents(entry.path(), is_dir)
                .is_ignore()
        });
    }
}

fn root_matches_cwd(root: &Path, cwd: Option<&Path>) -> bool {
    if root == Path::new(".") {
        return true;
    }
    let Some(cwd) = cwd else {
        return false;
    };
    if root == cwd {
        return true;
    }
    match (std::fs::canonicalize(root), std::fs::canonicalize(cwd)) {
        (Ok(r), Ok(c)) => r == c,
        _ => false,
    }
}

/// Emits `--ignore-file <root>/<name>` only when there is a single search root that matches
/// `cwd`. `rg --ignore-file` applies globally across all roots and anchors `/pattern` to `cwd`,
/// so emitting it for multiple roots or `root != cwd` causes cross-root bleed and broken
/// `/anchored.txt` rules.
pub fn root_ignore_file_args_with_cwd(
    paths: &[String],
    no_ignore: bool,
    no_ignore_files: bool,
    no_ignore_vcs: bool,
    no_ignore_dot: bool,
    cwd: Option<&Path>,
) -> Vec<String> {
    if no_ignore || no_ignore_files {
        return Vec::new();
    }

    let dot_root = [".".to_string()];
    let roots: &[String] = if paths.is_empty() { &dot_root } else { paths };
    if roots.len() != 1 {
        return Vec::new();
    }

    let root_path = Path::new(&roots[0]);
    if !root_matches_cwd(root_path, cwd) {
        return Vec::new();
    }

    let mut operands = Vec::new();
    for ignore_name in ROOT_IGNORE_FILENAMES {
        if ignore_name == ".gitignore" && no_ignore_vcs {
            continue;
        }
        if ignore_name != ".gitignore" && no_ignore_dot {
            continue;
        }
        let ignore_path = root_path.join(ignore_name);
        if ignore_path.is_file() {
            operands.push("--ignore-file".to_string());
            operands.push(ignore_path.to_string_lossy().into_owned());
        }
    }
    operands
}
