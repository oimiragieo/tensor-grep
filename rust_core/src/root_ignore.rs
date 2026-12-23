use anyhow::Context;
use ignore::overrides::{Override, OverrideBuilder};
use ignore::WalkBuilder;
use std::path::Path;

/// Builds a shared `Override` matcher anchored at `cwd` when `globs` is non-empty.
pub fn build_glob_overrides(globs: &[String]) -> anyhow::Result<Option<Override>> {
    if globs.is_empty() {
        return Ok(None);
    }
    let mut ov = OverrideBuilder::new(
        std::env::current_dir()
            .context("failed to resolve current directory for glob overrides")?,
    );
    for glob in globs {
        ov.add(glob)
            .with_context(|| format!("failed to add glob override '{glob}'"))?;
    }
    Ok(Some(
        ov.build()
            .context("failed to build ignore override matcher")?,
    ))
}

/// Ordered lowest-to-highest precedence so `rg --ignore-file` (where later flags override
/// earlier ones) matches ripgrep's `.rgignore` > `.ignore` > `.gitignore` precedence.
pub const ROOT_IGNORE_FILENAMES: [&str; 3] = [".gitignore", ".ignore", ".rgignore"];

/// Configures per-root ignore handling on `builder`:
/// - Enables `.rgignore` discovery at root and nested levels when `!no_ignore && !no_ignore_files && !no_ignore_dot`.
/// - Inside a git repo, relies on `WalkBuilder` native `.gitignore` discovery (including nested negations).
/// - Outside a git repo, anchors `builder.current_dir(root)` and adds `root/.gitignore` when present
///   as a regular file so `.rgignore > .ignore > .gitignore` holds without cross-root bleed.
pub fn attach_root_ignore_filter(
    builder: &mut WalkBuilder,
    root: &Path,
    no_ignore: bool,
    no_ignore_vcs: bool,
    no_ignore_dot: bool,
    no_ignore_files: bool,
) {
    if no_ignore || no_ignore_files {
        return;
    }
    if !no_ignore_dot {
        builder.add_custom_ignore_filename(".rgignore");
    }
    let cwd = std::env::current_dir().ok();
    if !no_ignore_vcs && !has_git_ancestor(root, cwd.as_deref()) {
        builder.current_dir(root);
        let gitignore_path = root.join(".gitignore");
        if std::fs::symlink_metadata(&gitignore_path).is_ok_and(|meta| meta.is_file()) {
            let _ = builder.add_ignore(&gitignore_path);
        }
    }
}

fn has_git_ancestor(root: &Path, cwd: Option<&Path>) -> bool {
    let abs = if root.is_absolute() {
        root.to_path_buf()
    } else if let Some(cwd) = cwd {
        cwd.join(root)
    } else {
        return false;
    };
    let resolved = std::fs::canonicalize(&abs).unwrap_or(abs);
    resolved.ancestors().any(|dir| dir.join(".git").exists())
}

/// Returns `true` when `rg_passthrough` cannot safely honor a non-git root's `.gitignore`
/// because there are multiple roots or a single root != `cwd`, and at least one non-git root
/// has a `.gitignore` file. Callers should fall back to native CPU search so each root's
/// `.gitignore` is anchored and scoped per-root without cross-root bleed or path-format drift.
pub fn needs_per_root_gitignore_scoping(
    paths: &[String],
    no_ignore: bool,
    no_ignore_files: bool,
    no_ignore_vcs: bool,
    require_git: bool,
    cwd: Option<&Path>,
) -> bool {
    if no_ignore || no_ignore_files || no_ignore_vcs || require_git {
        return false;
    }
    let dot_root = [".".to_string()];
    let roots: &[String] = if paths.is_empty() { &dot_root } else { paths };
    if roots.len() == 1 && root_matches_cwd(Path::new(&roots[0]), cwd) {
        return false;
    }
    roots.iter().any(|raw| {
        let root = Path::new(raw);
        let has_gitignore =
            std::fs::symlink_metadata(root.join(".gitignore")).is_ok_and(|m| m.is_file());
        has_gitignore && !has_git_ancestor(root, cwd)
    })
}

pub fn needs_per_root_gitignore_scoping_for_rg(
    args: &crate::rg_passthrough::RipgrepSearchArgs,
) -> bool {
    needs_per_root_gitignore_scoping(
        &args.paths,
        args.no_ignore,
        args.no_ignore_files,
        args.no_ignore_vcs,
        args.require_git,
        std::env::current_dir().ok().as_deref(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use ignore::overrides::OverrideBuilder;

    #[test]
    fn root_ignore_precedence_ignore_reincludes_gitignore_and_rgignore_overrides_ignore() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join(".gitignore"), "keep.txt\nboth.txt\n").unwrap();
        std::fs::write(dir.path().join(".ignore"), "!keep.txt\n!both.txt\n").unwrap();
        std::fs::write(dir.path().join(".rgignore"), "both.txt\n").unwrap();
        std::fs::write(dir.path().join("keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("both.txt"), "both\n").unwrap();

        let mut builder = WalkBuilder::new(dir.path());
        attach_root_ignore_filter(&mut builder, dir.path(), false, false, false, false);
        let walked: Vec<String> = builder
            .build()
            .map(|e| e.unwrap())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert_eq!(walked, vec!["keep.txt".to_string()]);
    }

    #[test]
    fn attach_root_ignore_filter_honors_glob_whitelist_over_root_gitignore() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join(".gitignore"), "keep.txt\nother.txt\n").unwrap();
        std::fs::write(dir.path().join("keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("other.txt"), "other\n").unwrap();

        let mut ov = OverrideBuilder::new(dir.path());
        ov.add("keep.txt").unwrap();
        let ov = ov.build().unwrap();

        let mut builder = WalkBuilder::new(dir.path());
        attach_root_ignore_filter(&mut builder, dir.path(), false, false, false, false);
        builder.overrides(ov);

        let walked: Vec<String> = builder
            .build()
            .map(|e| e.unwrap())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert_eq!(walked, vec!["keep.txt".to_string()]);
    }

    #[test]
    fn attach_root_ignore_filter_prunes_ignored_dir_even_with_positive_glob_matching_rg() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("dir")).unwrap();
        std::fs::write(dir.path().join(".gitignore"), "dir/\n").unwrap();
        std::fs::write(dir.path().join("dir/keep.txt"), "keep\n").unwrap();

        let mut ov = OverrideBuilder::new(dir.path());
        ov.add("**/dir/keep.txt").unwrap();
        let ov = ov.build().unwrap();

        let mut builder = WalkBuilder::new(dir.path());
        attach_root_ignore_filter(&mut builder, dir.path(), false, false, false, false);
        builder.overrides(ov);

        let walked: Vec<String> = builder
            .build()
            .map(|e| e.unwrap())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert!(
            walked.is_empty(),
            "dir/ in .gitignore must prune dir/ like rg, got {walked:?}"
        );
    }

    #[test]
    fn attach_root_ignore_filter_honors_nested_glob_whitelist_under_ignored_dir_files() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("dir")).unwrap();
        std::fs::write(dir.path().join(".gitignore"), "dir/*\n").unwrap();
        std::fs::write(dir.path().join("dir/keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("dir/drop.txt"), "drop\n").unwrap();

        let mut ov = OverrideBuilder::new(dir.path());
        ov.add("dir/keep.txt").unwrap();
        let ov = ov.build().unwrap();

        let mut builder = WalkBuilder::new(dir.path());
        attach_root_ignore_filter(&mut builder, dir.path(), false, false, false, false);
        builder.overrides(ov);

        let walked: Vec<String> = builder
            .build()
            .map(|e| e.unwrap())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert_eq!(walked, vec!["keep.txt".to_string()]);
    }

    #[test]
    fn attach_root_ignore_filter_honors_dot_ignore_and_rgignore_in_git_and_non_git_nested() {
        // Git repo: nested sub/.gitignore negation and nested sub/.rgignore override.
        let git_dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(git_dir.path().join(".git")).unwrap();
        std::fs::create_dir_all(git_dir.path().join("sub")).unwrap();
        std::fs::write(git_dir.path().join(".gitignore"), "*.log\n").unwrap();
        std::fs::write(
            git_dir.path().join("sub/.gitignore"),
            "!keep.log\n!both.log\n",
        )
        .unwrap();
        std::fs::write(git_dir.path().join("sub/.rgignore"), "both.log\n").unwrap();
        std::fs::write(git_dir.path().join("root.log"), "drop\n").unwrap();
        std::fs::write(git_dir.path().join("sub/keep.log"), "keep\n").unwrap();
        std::fs::write(git_dir.path().join("sub/both.log"), "drop\n").unwrap();

        let mut builder = WalkBuilder::new(git_dir.path());
        attach_root_ignore_filter(&mut builder, git_dir.path(), false, false, false, false);
        let walked: Vec<String> = builder
            .build()
            .map(|e| e.unwrap())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        assert_eq!(walked, vec!["keep.log".to_string()]);

        // Non-git repo: anchored /root.txt + nested sub/.ignore reinclusion + sub/.rgignore.
        let non_git = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(non_git.path().join("sub")).unwrap();
        std::fs::write(non_git.path().join(".gitignore"), "/anchored.txt\ndir/*\n").unwrap();
        std::fs::write(non_git.path().join("anchored.txt"), "drop\n").unwrap();
        std::fs::write(non_git.path().join("sub/anchored.txt"), "keep\n").unwrap();
        std::fs::write(non_git.path().join("sub/.ignore"), "!nested.txt\n").unwrap();
        std::fs::write(non_git.path().join("sub/.rgignore"), "rgdrop.txt\n").unwrap();
        std::fs::write(non_git.path().join("sub/nested.txt"), "keep\n").unwrap();
        std::fs::write(non_git.path().join("sub/rgdrop.txt"), "drop\n").unwrap();

        let mut ng_builder = WalkBuilder::new(non_git.path());
        attach_root_ignore_filter(&mut ng_builder, non_git.path(), false, false, false, false);
        let mut ng_walked: Vec<String> = ng_builder
            .build()
            .map(|e| e.unwrap())
            .filter(|e| e.file_type().is_some_and(|ft| ft.is_file()))
            .filter_map(|e| {
                e.path()
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
            })
            .collect();
        ng_walked.sort();
        assert_eq!(
            ng_walked,
            vec!["anchored.txt".to_string(), "nested.txt".to_string()]
        );
    }

    #[test]
    fn needs_per_root_gitignore_scoping_detects_non_git_multi_and_off_cwd_roots() {
        let dir_a = tempfile::tempdir().unwrap();
        let dir_b = tempfile::tempdir().unwrap();
        std::fs::write(dir_a.path().join(".gitignore"), "skip.txt\n").unwrap();
        let path_a = dir_a.path().to_string_lossy().into_owned();
        let path_b = dir_b.path().to_string_lossy().into_owned();

        assert!(!needs_per_root_gitignore_scoping(
            std::slice::from_ref(&path_a),
            false,
            false,
            false,
            false,
            Some(dir_a.path()),
        ));
        assert!(needs_per_root_gitignore_scoping(
            std::slice::from_ref(&path_a),
            false,
            false,
            false,
            false,
            Some(dir_b.path()),
        ));
        assert!(needs_per_root_gitignore_scoping(
            &[path_a.clone(), path_b],
            false,
            false,
            false,
            false,
            Some(dir_a.path()),
        ));
        assert!(!needs_per_root_gitignore_scoping(
            std::slice::from_ref(&path_a),
            false,
            false,
            true,
            false,
            Some(dir_b.path()),
        ));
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
