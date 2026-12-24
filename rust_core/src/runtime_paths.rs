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

/// `python` from the activated environment, else from `PATH`, never one the current or a searched
/// directory supplies. Arguments that name a directory count as searched; text shaped like a share
/// path is never looked at.
pub(crate) fn python_on_path(args: &[String]) -> Result<PathBuf, Option<String>> {
    let searched: Vec<&Path> = std::iter::once(".")
        .chain(args.iter().map(String::as_str).filter(|argument| {
            !argument.starts_with('-')
                && !matches!(argument.as_bytes(), [b'\\' | b'/', b'\\' | b'/', ..])
        }))
        .map(Path::new)
        .filter(|path| path.is_dir())
        .collect();
    let name = if cfg!(windows) {
        "python.exe"
    } else {
        "python"
    };
    match activated_program(&[name]) {
        Some(activated) => Ok(activated),
        None => resolve_program(&[name], &searched),
    }
}

#[cfg(test)]
mod tests {
    use super::{developer_root, installed_python};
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
}
