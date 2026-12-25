use crate::trusted_program::{activated_program, resolve_program, unconfinable};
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

/// Everything in `args` that may name something the command reads: each argument, the value after
/// `=`, and the text attached to a short option. The caller keeps what exists. Counting too much
/// only refuses more. On Windows, merely looking at a network or device path reaches out to it.
fn searched_arguments(args: &[String]) -> Vec<&str> {
    let mut searched = Vec::new();
    for arg in args {
        searched.push(arg.as_str());
        if arg.starts_with('-') {
            searched.extend(arg.split_once('=').map(|(_, value)| value));
        }
        if arg.starts_with('-') && !arg.starts_with("--") {
            // `-cFILE`, and `-icFILE`: the value starts after one of the leading letters.
            let letters = arg.bytes().skip(1).take_while(u8::is_ascii_alphabetic);
            searched.extend((0..letters.count()).filter_map(|at| arg.get(at + 2..)));
        }
    }
    searched.retain(|value| !value.is_empty() && !is_remote(value));
    searched
}

fn is_remote(value: &str) -> bool {
    cfg!(windows)
        && (unconfinable(Path::new(value)).is_some()
            || value.replace('/', r"\").starts_with(r"\??\"))
}

/// `name` (`python`, or a bare `TG_SIDECAR_PYTHON`) from the activated environment, else from
/// `PATH`, never one the current or a searched directory supplies. Arguments that exist count as
/// searched, a file with its folder.
pub(crate) fn python_on_path(name: &str, args: &[String]) -> Result<PathBuf, Option<String>> {
    let searched: Vec<&Path> = std::iter::once(".")
        .chain(searched_arguments(args))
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

    fn searched(args: &[&str]) -> Vec<String> {
        let args: Vec<String> = args.iter().map(|arg| arg.to_string()).collect();
        searched_arguments(&args)
            .into_iter()
            .map(str::to_string)
            .collect()
    }

    #[test]
    fn every_argument_and_attached_value_counts() {
        let found = searched(&["--no-hidden", "--", "-e", "repo"]);
        assert!(found.contains(&"repo".to_string()), "{found:?}");
        for args in ["--path=repo", "-crepo", "-icrepo"] {
            let found = searched(&[args]);
            assert!(found.contains(&"repo".to_string()), "{args}: {found:?}");
        }
    }

    #[cfg(windows)]
    #[test]
    fn network_and_device_paths_are_never_looked_at() {
        for spelling in [
            r"\\host\share",
            "//host/share",
            r"\\?\UNC\host\share",
            r"\??\UNC\host\share",
            r"--path=\\host\share",
            r"-c\\host\share",
        ] {
            let found = searched(&[spelling]);
            assert!(
                found
                    .iter()
                    .all(|value| !value.contains("host") || value.starts_with('-')),
                "{spelling}: {found:?}"
            );
        }
        assert_eq!(searched(&[r"\\?\C:\repo"]), [r"\\?\C:\repo"]);
    }

    #[cfg(unix)]
    #[test]
    fn a_path_with_two_leading_slashes_is_local() {
        assert_eq!(searched(&["//home/me/repo"]), ["//home/me/repo"]);
    }
}
