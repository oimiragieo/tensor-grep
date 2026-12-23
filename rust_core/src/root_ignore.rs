use anyhow::Context;
use ignore::gitignore::{Gitignore, GitignoreBuilder, Glob};
use ignore::overrides::{Override, OverrideBuilder};
use ignore::{Match, WalkBuilder};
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
const ROOT_IGNORE_PRECEDENCE_DESC: [&str; 3] = [".rgignore", ".ignore", ".gitignore"];

/// Per-root ignore matcher holding separate `Gitignore` instances in highest-to-lowest
/// precedence order (`.rgignore`, then `.ignore`, then `.gitignore`) so negation/reinclusion
/// across files matches `ignore::WalkBuilder` / ripgrep exactly.
pub struct RootIgnoreMatcher {
    matchers: Vec<Gitignore>,
    may_reinclude: bool,
}

impl RootIgnoreMatcher {
    pub fn may_reinclude_under_dir(&self) -> bool {
        self.may_reinclude
    }

    pub fn matched_path_or_any_parents(&self, path: &Path, is_dir: bool) -> Match<&Glob> {
        for matcher in &self.matchers {
            let m = matcher.matched_path_or_any_parents(path, is_dir);
            if !m.is_none() {
                return m;
            }
        }
        Match::None
    }
}

/// Builds a per-root `RootIgnoreMatcher` anchored at `root` (so `/anchored.txt` resolves
/// relative to `root`, not `cwd`) without bleeding across sibling roots.
pub fn build_root_ignore_matcher(
    root: &Path,
    no_ignore: bool,
    no_ignore_vcs: bool,
    no_ignore_dot: bool,
    no_ignore_files: bool,
) -> Option<RootIgnoreMatcher> {
    if no_ignore || no_ignore_files {
        return None;
    }
    let mut matchers = Vec::new();
    let mut may_reinclude = false;
    for ignore_name in ROOT_IGNORE_PRECEDENCE_DESC {
        if ignore_name == ".gitignore" && no_ignore_vcs {
            continue;
        }
        if ignore_name != ".gitignore" && no_ignore_dot {
            continue;
        }
        let ignore_path = root.join(ignore_name);
        if std::fs::symlink_metadata(&ignore_path).is_ok_and(|meta| meta.is_file()) {
            let mut gi = GitignoreBuilder::new(root);
            let _ = gi.add(ignore_path);
            if let Ok(built) = gi.build() {
                if ignore_name != ".gitignore" && built.num_whitelists() > 0 {
                    may_reinclude = true;
                }
                matchers.push(built);
            }
        }
    }
    if matchers.is_empty() {
        return None;
    }
    Some(RootIgnoreMatcher {
        matchers,
        may_reinclude,
    })
}

/// Attaches a per-root ignore filter to `builder` so root-level ignore files are scoped to
/// `root` and anchored at `root` rather than `cwd`. Any `--glob` whitelist (`Override`) is
/// checked first so explicit positive globs override root ignore exclusions.
pub fn attach_root_ignore_filter(
    builder: &mut WalkBuilder,
    root: &Path,
    no_ignore: bool,
    no_ignore_vcs: bool,
    no_ignore_dot: bool,
    no_ignore_files: bool,
    overrides: Option<Override>,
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
            if let Some(ov) = overrides.as_ref() {
                let m = ov.matched(entry.path(), is_dir);
                if m.is_whitelist() {
                    return true;
                }
                if m.is_ignore() {
                    return false;
                }
                if is_dir && ov.num_whitelists() > 0 {
                    return true;
                }
            }
            if is_dir && matcher.may_reinclude_under_dir() {
                return true;
            }
            !matcher
                .matched_path_or_any_parents(entry.path(), is_dir)
                .is_ignore()
        });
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

        let matcher = build_root_ignore_matcher(dir.path(), false, false, false, false)
            .expect("matcher should build");
        assert!(
            !matcher
                .matched_path_or_any_parents(&dir.path().join("keep.txt"), false)
                .is_ignore(),
            ".ignore `!keep.txt` must reincluded file excluded by .gitignore"
        );
        assert!(
            matcher
                .matched_path_or_any_parents(&dir.path().join("both.txt"), false)
                .is_ignore(),
            ".rgignore `both.txt` must override .ignore `!both.txt`"
        );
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
        attach_root_ignore_filter(
            &mut builder,
            dir.path(),
            false,
            false,
            false,
            false,
            Some(ov.clone()),
        );
        builder.overrides(ov);

        let walked: Vec<String> = builder
            .build()
            .filter_map(|e| e.ok())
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
    fn root_ignore_matcher_reincludes_file_under_ignored_dir_from_dot_ignore() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("dir")).unwrap();
        std::fs::write(dir.path().join(".gitignore"), "dir/\n").unwrap();
        std::fs::write(dir.path().join(".ignore"), "!dir/keep.txt\n").unwrap();
        std::fs::write(dir.path().join("dir/keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("dir/drop.txt"), "drop\n").unwrap();

        let matcher = build_root_ignore_matcher(dir.path(), false, false, false, false)
            .expect("matcher should build");
        assert!(matcher.may_reinclude_under_dir());
        assert!(
            matcher
                .matched_path_or_any_parents(&dir.path().join("dir/keep.txt"), false)
                .is_whitelist(),
            ".ignore `!dir/keep.txt` must return Whitelist before checking parent dir/"
        );
        assert!(
            matcher
                .matched_path_or_any_parents(&dir.path().join("dir/drop.txt"), false)
                .is_ignore(),
            ".gitignore `dir/` must still ignore dir/drop.txt"
        );
    }

    #[test]
    fn attach_root_ignore_filter_honors_nested_glob_whitelist_under_ignored_dir() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("dir")).unwrap();
        std::fs::write(dir.path().join(".gitignore"), "dir/\n").unwrap();
        std::fs::write(dir.path().join("dir/keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("dir/drop.txt"), "drop\n").unwrap();

        let mut ov = OverrideBuilder::new(dir.path());
        ov.add("dir/keep.txt").unwrap();
        let ov = ov.build().unwrap();

        let mut builder = WalkBuilder::new(dir.path());
        attach_root_ignore_filter(
            &mut builder,
            dir.path(),
            false,
            false,
            false,
            false,
            Some(ov.clone()),
        );
        builder.overrides(ov);

        let walked: Vec<String> = builder
            .build()
            .filter_map(|e| e.ok())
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
    fn attach_root_ignore_filter_honors_dot_ignore_reinclusion_under_ignored_dir() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("dir")).unwrap();
        std::fs::write(dir.path().join(".gitignore"), "dir/\n").unwrap();
        std::fs::write(dir.path().join(".ignore"), "!dir/keep.txt\n").unwrap();
        std::fs::write(dir.path().join("dir/keep.txt"), "keep\n").unwrap();
        std::fs::write(dir.path().join("dir/drop.txt"), "drop\n").unwrap();

        let mut builder = WalkBuilder::new(dir.path());
        attach_root_ignore_filter(&mut builder, dir.path(), false, false, false, false, None);

        let walked: Vec<String> = builder
            .build()
            .filter_map(|e| e.ok())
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
