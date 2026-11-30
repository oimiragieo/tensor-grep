use anyhow::Context;
use serde::Deserialize;
use std::env;
use std::path::{Path, PathBuf};

pub(crate) const MCP_PRIMARY_PATH_AUTH_ENV: &str = "TG_MCP_PRIMARY_PATH_AUTHORIZATION";

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct McpPrimaryPathAuthorization {
    version: u8,
    root: PathBuf,
    path: PathBuf,
    scope: PathBuf,
    is_directory: bool,
    scope_identity: [String; 2],
    leaf_identity: Option<[String; 2]>,
}

pub(crate) struct McpPrimaryPathPin {
    _scope: tensor_grep_rs::safe_write::AnchoredDirectory,
    _leaf: Option<std::sync::Arc<tensor_grep_rs::safe_write::AnchoredTarget>>,
    pub(crate) operation_path: String,
}

impl Drop for McpPrimaryPathPin {
    fn drop(&mut self) {
        tensor_grep_rs::safe_write::clear_mcp_primary_target();
    }
}

pub(crate) fn prepare_mcp_primary_path_pin(
    path: &str,
) -> anyhow::Result<Option<McpPrimaryPathPin>> {
    let Some(raw) = env::var_os(MCP_PRIMARY_PATH_AUTH_ENV) else {
        return Ok(None);
    };
    use tensor_grep_rs::safe_write::AnchoredDirectory;

    let raw = raw
        .into_string()
        .map_err(|_| anyhow::anyhow!("MCP primary path authorization is not UTF-8"))?;
    let authorization: McpPrimaryPathAuthorization =
        serde_json::from_str(&raw).context("invalid MCP primary path authorization")?;
    anyhow::ensure!(
        authorization.version == 1,
        "unsupported MCP primary path authorization"
    );
    let path = Path::new(path);
    anyhow::ensure!(
        authorization.path == path,
        "MCP primary path authorization mismatch"
    );
    anyhow::ensure!(
        authorization.scope.starts_with(&authorization.root),
        "MCP primary scope escapes the trusted root"
    );
    if authorization.is_directory {
        anyhow::bail!("MCP AST rewrite directory scopes are unavailable; provide a file path");
    } else {
        anyhow::ensure!(
            authorization.path.parent() == Some(authorization.scope.as_path())
                && authorization.path.file_name().is_some()
                && authorization.leaf_identity.is_some(),
            "invalid MCP file authorization"
        );
    }

    let scope = AnchoredDirectory::open(&authorization.scope)?;
    anyhow::ensure!(
        scope.authorization_identity()? == authorization.scope_identity,
        "MCP primary scope changed after confinement"
    );
    let target = std::sync::Arc::new(
        scope.target(
            authorization
                .path
                .file_name()
                .ok_or_else(|| anyhow::anyhow!("MCP primary file has no leaf name"))?,
        )?,
    );
    anyhow::ensure!(
        Some(target.authorization_identity()?) == authorization.leaf_identity,
        "MCP primary file changed after confinement"
    );
    scope.change_current_dir()?;
    tensor_grep_rs::safe_write::register_mcp_primary_target(target.clone())?;
    let operation_path = authorization
        .path
        .file_name()
        .ok_or_else(|| anyhow::anyhow!("MCP primary file has no leaf name"))?
        .to_string_lossy()
        .into_owned();
    Ok(Some(McpPrimaryPathPin {
        _scope: scope,
        _leaf: Some(target),
        operation_path,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::sync::Mutex;
    use tensor_grep_rs::backend_ast::AstBackend;
    use tensor_grep_rs::safe_write::AnchoredDirectory;

    static CWD_LOCK: Mutex<()> = Mutex::new(());

    struct RestoreCwd(PathBuf);

    impl Drop for RestoreCwd {
        fn drop(&mut self) {
            let _ = std::env::set_current_dir(&self.0);
        }
    }

    struct RestoreEnv(Option<std::ffi::OsString>);

    impl Drop for RestoreEnv {
        fn drop(&mut self) {
            if let Some(value) = self.0.take() {
                std::env::set_var(MCP_PRIMARY_PATH_AUTH_ENV, value);
            } else {
                std::env::remove_var(MCP_PRIMARY_PATH_AUTH_ENV);
            }
        }
    }

    fn authorization(root: &Path, target: &Path, is_directory: bool) -> serde_json::Value {
        let scope = if is_directory {
            target
        } else {
            target.parent().unwrap()
        };
        let scope_identity = AnchoredDirectory::open(scope)
            .unwrap()
            .authorization_identity()
            .unwrap();
        let leaf_identity = if is_directory {
            None
        } else {
            Some(
                AnchoredDirectory::open(scope)
                    .unwrap()
                    .target(target.file_name().unwrap())
                    .unwrap()
                    .authorization_identity()
                    .unwrap(),
            )
        };
        let version = 1u8;
        serde_json::json!({
            "version": version,
            "root": root,
            "path": target,
            "scope": scope,
            "is_directory": is_directory,
            "scope_identity": scope_identity,
            "leaf_identity": leaf_identity,
        })
    }

    #[test]
    fn mcp_directory_rewrite_refuses_unanchored_descendant_scans() {
        let _lock = CWD_LOCK.lock().unwrap();
        let _restore_env = RestoreEnv(std::env::var_os(MCP_PRIMARY_PATH_AUTH_ENV));
        let fixture = tempfile::tempdir().unwrap();
        let root = fixture.path().join("root");
        let scan = root.join("scan");
        let outside = root.join("outside");
        fs::create_dir_all(&scan).unwrap();
        fs::create_dir_all(&outside).unwrap();
        let source = scan.join("target.py");
        let outside_source = outside.join("target.py");
        fs::write(&source, "value = 1\n").unwrap();
        fs::write(&outside_source, "value = 100\n").unwrap();

        std::env::set_var(
            MCP_PRIMARY_PATH_AUTH_ENV,
            authorization(&root, &scan, true).to_string(),
        );
        assert!(prepare_mcp_primary_path_pin(scan.to_str().unwrap()).is_err());
        assert_eq!(fs::read_to_string(source).unwrap(), "value = 1\n");
        assert_eq!(fs::read_to_string(outside_source).unwrap(), "value = 100\n");
    }

    #[test]
    fn mcp_file_rewrite_checks_authorized_leaf_identity() {
        let _lock = CWD_LOCK.lock().unwrap();
        let original_cwd = std::env::current_dir().unwrap();
        let _restore_cwd = RestoreCwd(original_cwd);
        let original_cwd = std::env::current_dir().unwrap();
        let _restore_cwd = RestoreCwd(original_cwd);
        let _restore_env = RestoreEnv(std::env::var_os(MCP_PRIMARY_PATH_AUTH_ENV));
        let fixture = tempfile::tempdir().unwrap();
        let source = fixture.path().join("target.py");
        fs::write(&source, "value = 1\n").unwrap();
        let mut auth = authorization(fixture.path(), &source, false);
        auth["leaf_identity"] = serde_json::json!(["0", "0"]);
        std::env::set_var(MCP_PRIMARY_PATH_AUTH_ENV, auth.to_string());
        assert!(prepare_mcp_primary_path_pin(source.to_str().unwrap()).is_err());
        assert_eq!(fs::read_to_string(source).unwrap(), "value = 1\n");
    }

    #[test]
    fn mcp_file_rewrite_uses_the_retained_leaf_after_name_replacement() {
        let _lock = CWD_LOCK.lock().unwrap();
        let original_cwd = std::env::current_dir().unwrap();
        let _restore_cwd = RestoreCwd(original_cwd);
        let _restore_env = RestoreEnv(std::env::var_os(MCP_PRIMARY_PATH_AUTH_ENV));
        let fixture = tempfile::tempdir().unwrap();
        let root = fixture.path().join("root");
        let source = root.join("target.py");
        let moved = root.join("target.original.py");
        let outside = root.join("outside.py");
        fs::create_dir_all(&root).unwrap();
        fs::write(&source, "value = 1\n").unwrap();
        fs::write(&outside, "secret_value = 900\n").unwrap();
        std::env::set_var(
            MCP_PRIMARY_PATH_AUTH_ENV,
            authorization(&root, &source, false).to_string(),
        );
        let pin = prepare_mcp_primary_path_pin(source.to_str().unwrap())
            .unwrap()
            .unwrap();

        fs::rename(&source, &moved).unwrap();
        fs::copy(&outside, &source).unwrap();
        let backend = AstBackend::new();
        let error = backend
            .plan_rewrites(
                "secret_value = 900",
                "secret_value = 901",
                "python",
                &pin.operation_path,
            )
            .unwrap_err();
        assert!(!error.to_string().contains("secret_value = 900"));
        assert_eq!(fs::read_to_string(&source).unwrap(), "secret_value = 900\n");
        assert_eq!(fs::read_to_string(&moved).unwrap(), "value = 1\n");
    }

    #[cfg(unix)]
    #[test]
    fn mcp_file_apply_refuses_replacement_after_plan() {
        let _lock = CWD_LOCK.lock().unwrap();
        let original_cwd = std::env::current_dir().unwrap();
        let _restore_cwd = RestoreCwd(original_cwd);
        let _restore_env = RestoreEnv(std::env::var_os(MCP_PRIMARY_PATH_AUTH_ENV));
        let fixture = tempfile::tempdir().unwrap();
        let root = fixture.path().join("root");
        let source = root.join("target.py");
        let moved = root.join("target.original.py");
        let outside = root.join("outside.py");
        fs::create_dir_all(&root).unwrap();
        fs::write(&source, "value = 1\n").unwrap();
        fs::write(&outside, "value = 900\n").unwrap();
        std::env::set_var(
            MCP_PRIMARY_PATH_AUTH_ENV,
            authorization(&root, &source, false).to_string(),
        );
        let pin = prepare_mcp_primary_path_pin(source.to_str().unwrap())
            .unwrap()
            .unwrap();
        let backend = AstBackend::new();
        let plan = backend
            .plan_rewrites("value = 1", "value = 2", "python", &pin.operation_path)
            .unwrap();
        assert_eq!(plan.total_edits, 1);
        fs::rename(&source, &moved).unwrap();
        fs::copy(&outside, &source).unwrap();

        assert!(AstBackend::apply_rewrites(&plan).is_err());
        assert_eq!(fs::read_to_string(&source).unwrap(), "value = 900\n");
        assert_eq!(fs::read_to_string(&moved).unwrap(), "value = 1\n");
    }

    #[cfg(unix)]
    #[test]
    fn mcp_file_root_does_not_walk_a_replacement_directory() {
        let _lock = CWD_LOCK.lock().unwrap();
        let original_cwd = std::env::current_dir().unwrap();
        let _restore_cwd = RestoreCwd(original_cwd);
        let _restore_env = RestoreEnv(std::env::var_os(MCP_PRIMARY_PATH_AUTH_ENV));
        let fixture = tempfile::tempdir().unwrap();
        let root = fixture.path().join("root");
        let source = root.join("target.py");
        let moved = root.join("target.original.py");
        fs::create_dir_all(&root).unwrap();
        fs::write(&source, "value = 1\n").unwrap();
        std::env::set_var(
            MCP_PRIMARY_PATH_AUTH_ENV,
            authorization(&root, &source, false).to_string(),
        );
        let pin = prepare_mcp_primary_path_pin(source.to_str().unwrap())
            .unwrap()
            .unwrap();
        let original_plan = AstBackend::new()
            .plan_rewrites("value = 1", "value = 2", "python", &pin.operation_path)
            .unwrap();
        fs::rename(&source, &moved).unwrap();
        let nested = source.join("nested.py");
        fs::create_dir_all(source.join("children")).unwrap();
        fs::write(&nested, "secret_value = 900\n").unwrap();

        let error = AstBackend::new()
            .plan_rewrites(
                "secret_value = 900",
                "secret_value = 901",
                "python",
                &pin.operation_path,
            )
            .unwrap_err();
        assert!(!error.to_string().contains("secret_value = 900"));
        let diff_error = original_plan.generate_diff().unwrap_err();
        assert!(!diff_error.to_string().contains("secret_value = 900"));
        let apply_error = AstBackend::new()
            .plan_and_apply(
                "secret_value = 900",
                "secret_value = 901",
                "python",
                &pin.operation_path,
            )
            .unwrap_err();
        assert!(!apply_error.to_string().contains("secret_value = 900"));
        assert_eq!(fs::read_to_string(&nested).unwrap(), "secret_value = 900\n");
        assert_eq!(fs::read_to_string(&moved).unwrap(), "value = 1\n");
    }
}
