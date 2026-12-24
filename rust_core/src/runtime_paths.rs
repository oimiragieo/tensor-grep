use crate::trusted_program::{activated_program, resolve_program};
use std::env;
use std::path::{Path, PathBuf};

pub fn resolve_explicit_file_override(env_var: &str) -> Option<PathBuf> {
    let path = env::var_os(env_var)?;
    let candidate = PathBuf::from(&path);

    if candidate.is_file() {
        return Some(candidate);
    }

    eprintln!(
        "warning: ignoring {env_var} override `{}` because it is not a file",
        candidate.display()
    );
    None
}

/// `<root>` when `exe` is `<root>/rust_core/target/<profile>/tg`: a build made in this checkout.
pub(crate) fn developer_root(exe: &Path) -> Option<&Path> {
    let mut up = exe.ancestors().skip(2);
    let (target, rust_core, root) = (up.next()?, up.next()?, up.next()?);
    (target.file_name()? == "target" && rust_core.file_name()? == "rust_core").then_some(root)
}

/// The interpreter of the environment `tg` is installed in: beside it, or where one of the
/// shipped layouts puts it. Never anything found by walking further up.
pub(crate) fn installed_python(exe: &Path) -> Option<PathBuf> {
    let (scripts, name) = if cfg!(windows) {
        ("Scripts", "python.exe")
    } else {
        ("bin", "python")
    };
    let venv = |root: &Path| root.join(".venv").join(scripts).join(name);
    let named = |dir: &Path, expected: &str| {
        dir.file_name()
            .is_some_and(|found| found.eq_ignore_ascii_case(expected))
    };
    let exe_dir = exe.parent()?;
    let mut candidates = vec![exe_dir.join(name)];
    if let Some(parent) = exe_dir.parent() {
        // The managed install.
        if named(exe_dir, "bin") && named(parent, ".tensor-grep") {
            candidates.push(venv(parent));
        }
        // A Windows pip install outside a virtual environment.
        if cfg!(windows) && named(exe_dir, "Scripts") {
            candidates.push(parent.join(name));
        }
    }
    candidates.extend(developer_root(exe).map(venv));
    candidates.into_iter().find(|candidate| candidate.is_file())
}

/// The arguments of `command` that may name something it reads. A `--flag=value` counts by its
/// value. A search pattern is left out where it is certain which argument it is, and text shaped
/// like a share path is never looked at.
fn searched_arguments<'a>(command: &str, args: &'a [String]) -> Vec<&'a str> {
    let (flags, long, letters): (&[&str], &[&str], &[char]) = match command {
        "search" => (&["-e", "--regexp"], &["--regexp="], &['e', 'f']),
        "run" => (&["-p", "--pattern"], &["--pattern="], &['p']),
        _ => (&[], &[], &[]),
    };
    // The first argument is the pattern unless some flag supplies one (or lists files).
    let first_is_pattern = !letters.is_empty()
        && !args.iter().any(|arg| {
            flags.contains(&arg.as_str())
                || long.iter().any(|prefix| arg.starts_with(prefix))
                || arg == "--files"
                || arg.starts_with("--file")
                || (arg.starts_with('-') && !arg.starts_with("--") && arg.contains(letters))
        });
    let mut searched = Vec::new();
    let mut is_pattern = false;
    for (index, arg) in args.iter().enumerate() {
        let after_flag = std::mem::take(&mut is_pattern);
        if (after_flag || (index == 0 && first_is_pattern)) && !arg.starts_with('-') {
            continue;
        }
        if flags.contains(&arg.as_str()) {
            is_pattern = true;
            continue;
        }
        if long.iter().any(|prefix| arg.starts_with(prefix)) {
            continue;
        }
        let value = match arg.strip_prefix('-') {
            Some(_) => match arg.split_once('=') {
                Some((_, value)) => value,
                None => continue,
            },
            None => arg,
        };
        let remote = matches!(
            value.as_bytes(),
            [b'\\' | b'/', b'\\' | b'/', ..] | [b'\\' | b'/', b'?', b'?', b'\\' | b'/', ..]
        );
        if !remote {
            searched.push(value);
        }
    }
    searched
}

/// `name` (`python`, or a bare `TG_SIDECAR_PYTHON`) from the activated environment, else from
/// `PATH`, never one the current or a searched directory supplies. Arguments that exist count as
/// searched, a file with its folder.
pub(crate) fn python_on_path(
    name: &str,
    command: &str,
    args: &[String],
) -> Result<PathBuf, Option<String>> {
    let searched: Vec<&Path> = std::iter::once(".")
        .chain(searched_arguments(command, args))
        .map(Path::new)
        .filter(|path| path.exists())
        .collect();
    // Windows starts an `.exe`: a script of the bare name must not shadow one later on `PATH`.
    let with_exe = format!("{name}.exe");
    let names = [if cfg!(windows) && Path::new(name).extension().is_none() {
        with_exe.as_str()
    } else {
        name
    }];
    match activated_program(&names) {
        Some(activated) => Ok(activated),
        None => resolve_program(&names, &searched),
    }
}

#[cfg(test)]
mod tests {
    use super::{developer_root, installed_python, searched_arguments};
    use std::fs;
    use std::path::{Path, PathBuf};

    fn file(path: PathBuf) -> PathBuf {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, b"x").unwrap();
        path
    }

    #[test]
    fn only_the_named_layouts_are_looked_at() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let (scripts, name) = if cfg!(windows) {
            ("Scripts", "python.exe")
        } else {
            ("bin", "python")
        };
        let venv = file(root.join(".venv").join(scripts).join(name));
        file(root.join(name));
        for elsewhere in ["bin/tg", "a/b/tg", "rust_core/target/tg", ".venv/x/tg"] {
            assert_eq!(installed_python(&root.join(elsewhere)), None, "{elsewhere}");
        }
        let built = root.join("rust_core/target/release/tg");
        assert_eq!(installed_python(&built), Some(venv));

        let managed = root.join(".tensor-grep");
        let python = file(managed.join(".venv").join(scripts).join(name));
        assert_eq!(installed_python(&managed.join("bin/tg")), Some(python));

        let pip = file(root.join("Python3").join(name));
        let found = installed_python(&root.join("Python3/Scripts/tg.exe"));
        assert_eq!(found, cfg!(windows).then_some(pip));
    }

    #[test]
    fn a_developer_build_is_rust_core_target_profile() {
        let exe = Path::new("/w/rust_core/target/debug/tg");
        assert_eq!(developer_root(exe), Some(Path::new("/w")));
        assert_eq!(developer_root(Path::new("/w/target/debug/tg")), None);
    }

    fn searched(command: &str, args: &[&str]) -> Vec<String> {
        let args: Vec<String> = args.iter().map(|arg| arg.to_string()).collect();
        searched_arguments(command, &args)
            .into_iter()
            .map(str::to_string)
            .collect()
    }

    #[test]
    fn a_search_pattern_is_not_a_searched_path() {
        assert_eq!(searched("search", &["/usr/bin/env", "src"]), ["src"]);
        assert_eq!(searched("search", &["-e", "/usr/bin/env", "src"]), ["src"]);
        assert_eq!(
            searched("search", &["--regexp=/usr/bin/env", "src"]),
            ["src"]
        );
        assert_eq!(
            searched("run", &["--pattern", "/usr/bin/env", "src"]),
            ["src"]
        );
        // Where a flag supplies the pattern, the first argument is a path.
        assert_eq!(searched("search", &["repo", "-e", "x"]), ["repo"]);
        assert_eq!(searched("search", &["repo", "-ieneedle"]), ["repo"]);
        assert_eq!(searched("search", &["repo", "--files"]), ["repo"]);
        assert_eq!(searched("defs", &["repo", "Name"]), ["repo", "Name"]);
    }

    #[test]
    fn a_flag_value_after_an_equals_sign_is_searched() {
        assert_eq!(searched("diff-impact", &["--path=repo"]), ["repo"]);
    }

    #[test]
    fn text_shaped_like_a_share_path_is_never_looked_at() {
        for spelling in [
            r"\\host\share",
            "//host/share",
            r"\??\UNC\host\share",
            r"--path=\\host\share",
        ] {
            assert!(searched("defs", &[spelling]).is_empty(), "{spelling}");
        }
    }
}
