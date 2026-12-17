#![allow(unused_imports)]
use super::*;
use std::io::Read;

type YamlDiscoveryResult<T> = Result<(T, HashMap<String, u64>, HashMap<String, String>)>;

impl AstWorkflowOrchestrator {
    pub fn new(config_path: Option<&str>) -> Result<Self> {
        let current_dir = std::env::current_dir()?;
        Self::new_from(config_path, &current_dir)
    }

    pub(super) fn new_from(config_path: Option<&str>, current_dir: &Path) -> Result<Self> {
        let (resolved_config, root_dir) = if let Some(config_path) = config_path {
            let path = Path::new(config_path);
            let resolved = if path.is_absolute() {
                path.to_path_buf()
            } else {
                current_dir.join(path)
            };
            let root = resolved
                .parent()
                .context("Config file must have a parent directory")?
                .to_path_buf();
            (resolved, root)
        } else {
            let canonical_root = fs::canonicalize(current_dir)
                .context("Failed to resolve the project root for sgconfig.yml")?;
            let default_config = canonical_root.join("sgconfig.yml");
            let canonical_config = fs::canonicalize(&default_config).with_context(|| {
                format!(
                    "Config file {:?} not found. Use `tg new` to create one.",
                    default_config
                )
            })?;
            if !canonical_config.starts_with(&canonical_root) {
                anyhow::bail!("default sgconfig.yml escapes the project root");
            }
            (canonical_config, canonical_root)
        };

        if !resolved_config.is_file() {
            anyhow::bail!(
                "Config file {:?} not found. Use `tg new` to create one.",
                resolved_config
            );
        }

        Ok(Self {
            root_dir,
            config_path: resolved_config,
        })
    }

    fn canonical_config_path_string(&self) -> Result<String> {
        let canonical = fs::canonicalize(&self.config_path)
            .with_context(|| format!("Failed to canonicalize config {:?}", self.config_path))?;
        Ok(crate::clean_windows_extended_path(&canonical))
    }

    fn cache_filename(&self) -> String {
        use sha2::{Digest, Sha256};

        let canonical = self
            .canonical_config_path_string()
            .unwrap_or_else(|_| crate::clean_windows_extended_path(&self.config_path));
        if Path::new(&canonical)
            .file_name()
            .and_then(|name| name.to_str())
            == Some("sgconfig.yml")
        {
            return "project_data_v6.json".to_string();
        }
        let digest = format!("{:x}", Sha256::digest(canonical.as_bytes()));
        format!("project_data_v6_{}.json", &digest[..16])
    }

    pub fn load_config_with_identity(&self) -> Result<(AstProjectConfig, String, String)> {
        use sha2::{Digest, Sha256};

        let raw_bytes = fs::read(&self.config_path).context("Failed to read sgconfig.yml")?;
        let canonical_config_path = self.canonical_config_path_string()?;
        let config_sha256 = format!("{:x}", Sha256::digest(&raw_bytes));
        let content = std::str::from_utf8(&raw_bytes).context("Failed to read sgconfig.yml")?;
        let mut value: serde_yaml::Value =
            serde_yaml::from_str(content).context("Failed to parse sgconfig.yml")?;
        value
            .apply_merge()
            .context("Failed to parse sgconfig.yml")?;
        let mut config: AstProjectConfig =
            serde_yaml::from_value(value).context("Failed to parse sgconfig.yml")?;
        config.language = scaffold::canonicalize_ast_language(&config.language)?.to_string();
        Ok((config, canonical_config_path, config_sha256))
    }

    pub fn load_config(&self) -> Result<AstProjectConfig> {
        Ok(self.load_config_with_identity()?.0)
    }

    pub fn get_cache_dir(&self) -> PathBuf {
        self.root_dir.join(".tg_cache").join("ast")
    }

    pub fn get_cache_file(&self) -> PathBuf {
        self.get_cache_dir().join(self.cache_filename())
    }

    fn confine_subdir(&self, rel: &str) -> Result<PathBuf> {
        let relative = Path::new(rel);
        if relative.is_absolute()
            || relative.components().any(|component| {
                matches!(
                    component,
                    std::path::Component::ParentDir
                        | std::path::Component::RootDir
                        | std::path::Component::Prefix(_)
                )
            })
        {
            anyhow::bail!("configured directory must stay within the project root: {rel}");
        }

        let joined = self.root_dir.join(relative);
        match fs::symlink_metadata(&joined) {
            Ok(_) => {}
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(joined),
            Err(err) => {
                return Err(err).with_context(|| {
                    format!("Failed to inspect configured directory {:?}", joined)
                });
            }
        }
        let canonical_root = fs::canonicalize(&self.root_dir)?;
        let canonical = fs::canonicalize(&joined)?;
        if !canonical.starts_with(&canonical_root) {
            anyhow::bail!("configured directory escapes the project root: {rel}");
        }
        Ok(canonical)
    }

    pub fn load_cache(&self) -> Result<Option<ProjectDataV6>> {
        const MAX_PROJECT_CACHE_BYTES: u64 = 64 * 1024 * 1024;

        let cache_path = self.get_cache_file();
        let cache_file = match crate::index_cache::open_confined_regular_file(&cache_path) {
            Ok(file) => file,
            Err(_) => return Ok(None),
        };
        if cache_file.metadata()?.len() > MAX_PROJECT_CACHE_BYTES {
            return Ok(None);
        }
        let cache_mtime = cache_file.metadata()?.modified()?;
        let mut content = Vec::new();
        cache_file
            .take(MAX_PROJECT_CACHE_BYTES + 1)
            .read_to_end(&mut content)?;
        if content.len() as u64 > MAX_PROJECT_CACHE_BYTES {
            return Ok(None);
        }
        let canonical_root = fs::canonicalize(&self.root_dir)?;
        let Some(mac_key) = crate::machine_key::derive_existing_domain_mac_key(
            Some(&canonical_root),
            b"ast-project-cache-v6",
        )?
        else {
            return Ok(None);
        };
        let mut data: ProjectDataV6 = match verify_authenticated_project_cache(&content, &mac_key) {
            Some(data) => data,
            None => return Ok(None),
        };

        // M16 (F3): a legacy-schema cache (field absent/old) must not be served
        // even when mtime-validation passes -- its rule_specs lack composite
        // members and severity/message. Rebuild from source (callers treat
        // Ok(None) as a cache miss).
        if data.cache_schema_version != PROJECT_DATA_V6_SCHEMA_VERSION {
            return Ok(None);
        }

        let (current_cfg, current_config_path, current_config_sha256) =
            self.load_config_with_identity()?;
        let current_project_cfg = serde_json::to_value(&current_cfg)?;
        if data.config_path != current_config_path
            || data.config_sha256 != current_config_sha256
            || data.project_cfg != current_project_cfg
        {
            return Ok(None);
        }

        let config_mtime = fs::metadata(&self.config_path)?.modified()?;

        if config_mtime > cache_mtime {
            return Ok(None);
        }

        let mut confined_candidates = Vec::with_capacity(data.candidate_files.len());
        for path_str in &data.candidate_files {
            let Some(confined) = self.confined_cached_path(path_str, &canonical_root) else {
                return Ok(None);
            };
            confined_candidates.push(confined.to_string_lossy().into_owned());
        }
        data.candidate_files = confined_candidates;
        for test in &data.test_data {
            if let Some(path_str) = test.get("file").and_then(serde_json::Value::as_str) {
                if self
                    .confined_cached_path(path_str, &canonical_root)
                    .is_none()
                {
                    return Ok(None);
                }
            }
        }

        if !self.validate_cached_yaml_entries(
            &canonical_root,
            &data.validation_metadata.rule_files,
            &data.validation_metadata.rule_file_sha256,
        ) {
            return Ok(None);
        }

        if !self.validate_cached_yaml_entries(
            &canonical_root,
            &data.validation_metadata.test_files,
            &data.validation_metadata.test_file_sha256,
        ) {
            return Ok(None);
        }

        let Some(current_rule_keys) =
            self.enumerate_current_yaml_keys(&canonical_root, &current_cfg.rule_dirs, "rule")?
        else {
            return Ok(None);
        };
        let Some(recorded_rule_keys) = self.normalize_recorded_yaml_keys(
            data.validation_metadata.rule_files.keys(),
            &canonical_root,
        ) else {
            return Ok(None);
        };
        if current_rule_keys != recorded_rule_keys {
            return Ok(None);
        }

        let Some(current_test_keys) =
            self.enumerate_current_yaml_keys(&canonical_root, &current_cfg.test_dirs, "test")?
        else {
            return Ok(None);
        };
        let Some(recorded_test_keys) = self.normalize_recorded_yaml_keys(
            data.validation_metadata.test_files.keys(),
            &canonical_root,
        ) else {
            return Ok(None);
        };
        if current_test_keys != recorded_test_keys {
            return Ok(None);
        }

        for (path_str, recorded_mtime_ns) in &data.validation_metadata.tree_dirs {
            let Some(path) = self.confined_cached_path(path_str, &canonical_root) else {
                return Ok(None);
            };
            let actual_mtime = fs::metadata(&path)?.modified()?;
            let actual_ns = actual_mtime
                .duration_since(SystemTime::UNIX_EPOCH)?
                .as_nanos() as u64;
            if actual_ns != *recorded_mtime_ns {
                return Ok(None);
            }
        }

        Ok(Some(data))
    }

    fn validate_cached_yaml_entries(
        &self,
        canonical_root: &Path,
        recorded_mtimes: &HashMap<String, u64>,
        recorded_sha256: &HashMap<String, String>,
    ) -> bool {
        if recorded_sha256.len() != recorded_mtimes.len() {
            return false;
        }
        for (path_str, recorded_mtime_ns) in recorded_mtimes {
            let Some(expected_sha256) = recorded_sha256.get(path_str) else {
                return false;
            };
            let Some(raw_path) = self.lexical_confined_cached_path(path_str, canonical_root) else {
                return false;
            };
            let Ok((_content, actual_ns, actual_sha256)) =
                read_confined_yaml_under_root(canonical_root, &raw_path)
            else {
                return false;
            };
            if actual_ns != *recorded_mtime_ns || actual_sha256 != *expected_sha256 {
                return false;
            }
        }
        true
    }

    fn lexical_confined_cached_path(
        &self,
        path_str: &str,
        canonical_root: &Path,
    ) -> Option<PathBuf> {
        use std::path::Component;

        if path_str.is_empty() || path_str.contains('\0') {
            return None;
        }
        let raw_path = Path::new(path_str);
        let rel = if raw_path.is_absolute() {
            let clean_root = PathBuf::from(crate::clean_windows_extended_path(canonical_root));
            let clean_self_root = PathBuf::from(crate::clean_windows_extended_path(&self.root_dir));
            let clean_raw = PathBuf::from(crate::clean_windows_extended_path(raw_path));
            clean_raw
                .strip_prefix(&clean_root)
                .or_else(|_| raw_path.strip_prefix(canonical_root))
                .or_else(|_| raw_path.strip_prefix(&self.root_dir))
                .or_else(|_| clean_raw.strip_prefix(&clean_self_root))
                .ok()?
                .to_path_buf()
        } else {
            raw_path.to_path_buf()
        };

        let mut has_normal = false;
        for component in rel.components() {
            match component {
                Component::Normal(_) => has_normal = true,
                Component::CurDir => {}
                Component::ParentDir | Component::RootDir | Component::Prefix(_) => return None,
            }
        }
        has_normal.then(|| canonical_root.join(rel))
    }

    fn strip_root_prefix(path: &Path, root: &Path) -> Option<PathBuf> {
        use std::path::Component;

        let mut path_comps = path.components().filter(|c| *c != Component::CurDir);
        for root_comp in root.components().filter(|c| *c != Component::CurDir) {
            let path_comp = path_comps.next()?;
            #[cfg(windows)]
            let matches = std::mem::discriminant(&path_comp) == std::mem::discriminant(&root_comp)
                && path_comp.as_os_str().to_string_lossy().to_lowercase()
                    == root_comp.as_os_str().to_string_lossy().to_lowercase();
            #[cfg(not(windows))]
            let matches = path_comp == root_comp;
            if !matches {
                return None;
            }
        }
        Some(path_comps.collect())
    }

    fn normalize_yaml_rel_key(&self, path: &Path, canonical_root: &Path) -> Option<PathBuf> {
        use std::path::Component;

        let raw_str = path.to_str()?;
        if raw_str.is_empty() || raw_str.contains('\0') {
            return None;
        }
        let rel = if path.is_absolute() {
            let clean_path = PathBuf::from(crate::clean_windows_extended_path(path));
            [canonical_root, &self.root_dir]
                .into_iter()
                .find_map(|root| {
                    let clean_root = PathBuf::from(crate::clean_windows_extended_path(root));
                    Self::strip_root_prefix(&clean_path, &clean_root)
                        .or_else(|| Self::strip_root_prefix(path, root))
                })?
        } else {
            path.to_path_buf()
        };

        let mut normalized = PathBuf::new();
        for component in rel.components() {
            match component {
                Component::Normal(part) => normalized.push(part),
                Component::CurDir => {}
                Component::ParentDir | Component::RootDir | Component::Prefix(_) => return None,
            }
        }
        (!normalized.as_os_str().is_empty()).then_some(normalized)
    }

    fn normalize_recorded_yaml_keys<'a, I>(
        &self,
        keys: I,
        canonical_root: &Path,
    ) -> Option<std::collections::BTreeSet<PathBuf>>
    where
        I: IntoIterator<Item = &'a String>,
    {
        keys.into_iter()
            .try_fold(std::collections::BTreeSet::new(), |mut out, key| {
                let rel = self.normalize_yaml_rel_key(Path::new(key), canonical_root)?;
                out.insert(rel).then_some(out)
            })
    }

    fn enumerate_current_yaml_keys(
        &self,
        canonical_root: &Path,
        dirs: &[String],
        kind: &str,
    ) -> Result<Option<std::collections::BTreeSet<PathBuf>>> {
        let mut keys = std::collections::BTreeSet::new();
        for dir_rel in dirs {
            let Ok(dir_opt) = self.resolve_optional_subdir(dir_rel, kind) else {
                return Ok(None);
            };
            let Some(dir) = dir_opt else {
                continue;
            };
            for entry_res in walkdir::WalkDir::new(&dir) {
                let Ok(entry) = entry_res else {
                    return Ok(None);
                };
                if !entry.file_type().is_file() {
                    continue;
                }
                let path = entry.path();
                let ext = path.extension().and_then(|s| s.to_str()).unwrap_or("");
                if ext != "yml" && ext != "yaml" {
                    continue;
                }
                let Some(key) = self.normalize_yaml_rel_key(path, canonical_root) else {
                    return Ok(None);
                };
                keys.insert(key);
            }
        }
        Ok(Some(keys))
    }

    fn confined_cached_path(&self, path_str: &str, canonical_root: &Path) -> Option<PathBuf> {
        if path_str.is_empty() || path_str.contains('\0') {
            return None;
        }
        let path = Path::new(path_str);
        let joined = if path.is_absolute() {
            path.to_path_buf()
        } else {
            self.root_dir.join(path)
        };
        let canonical = fs::canonicalize(joined).ok()?;
        canonical.starts_with(canonical_root).then_some(canonical)
    }

    fn resolve_optional_subdir(&self, rel: &str, kind: &str) -> Result<Option<PathBuf>> {
        let dir = self.confine_subdir(rel)?;
        match fs::metadata(&dir) {
            Ok(_) => Ok(Some(dir)),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(err) => {
                Err(err).with_context(|| format!("Failed to access {kind} directory {:?}", dir))
            }
        }
    }

    pub fn discover_rules(
        &self,
        config: &AstProjectConfig,
    ) -> Result<(Vec<AstRuleSpec>, HashMap<String, u64>)> {
        let (specs, meta, _digests) = self.discover_rules_with_digests(config)?;
        Ok((specs, meta))
    }

    pub(super) fn discover_rules_with_digests(
        &self,
        config: &AstProjectConfig,
    ) -> YamlDiscoveryResult<Vec<AstRuleSpec>> {
        let mut specs = Vec::new();
        let mut meta = HashMap::new();
        let mut digests = HashMap::new();

        for rule_dir_rel in &config.rule_dirs {
            let Some(rule_dir) = self.resolve_optional_subdir(rule_dir_rel, "rule")? else {
                continue;
            };

            let entries = walkdir::WalkDir::new(&rule_dir)
                .into_iter()
                .map(|entry| entry.map_err(anyhow::Error::from));
            let (dir_specs, dir_meta, dir_digests) =
                self.discover_rules_from_entries(config, entries)?;
            specs.extend(dir_specs);
            meta.extend(dir_meta);
            digests.extend(dir_digests);
        }

        Ok((specs, meta, digests))
    }

    pub(super) fn discover_rules_from_entries<I>(
        &self,
        config: &AstProjectConfig,
        entries: I,
    ) -> YamlDiscoveryResult<Vec<AstRuleSpec>>
    where
        I: IntoIterator<Item = Result<walkdir::DirEntry>>,
    {
        let mut specs = Vec::new();
        let mut meta = HashMap::new();
        let mut digests = HashMap::new();

        for entry_res in entries {
            let entry = entry_res.context("Failed to traverse rule directory")?;
            if !entry.file_type().is_file() {
                continue;
            }
            let path = entry.path();
            let ext = path.extension().and_then(|s| s.to_str()).unwrap_or("");
            if ext != "yml" && ext != "yaml" {
                continue;
            }

            let (content, ns, sha256) = read_confined_yaml_under_root(&self.root_dir, path)?;
            let key = path.to_string_lossy().to_string();
            meta.insert(key.clone(), ns);
            digests.insert(key, sha256);

            let mut payload: serde_yaml::Value = serde_yaml::from_str(&content)?;
            payload.apply_merge()?;

            if let Some(rules) = payload.get("rules").and_then(|v| v.as_sequence()) {
                for (idx, item) in rules.iter().enumerate() {
                    if let Some(spec) =
                        self.parse_rule_item(item, &payload, config, path, Some(idx))?
                    {
                        specs.push(spec);
                    }
                }
            } else if let Some(spec) =
                self.parse_rule_item(&payload, &payload, config, path, None)?
            {
                specs.push(spec);
            }
        }

        Ok((specs, meta, digests))
    }

    pub(super) fn parse_rule_item(
        &self,
        item: &serde_yaml::Value,
        payload: &serde_yaml::Value,
        config: &AstProjectConfig,
        path: &Path,
        idx: Option<usize>,
    ) -> Result<Option<AstRuleSpec>> {
        let Some(members) = self.extract_rule_member_patterns(item) else {
            return Ok(None);
        };
        let id = item
            .get("id")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string())
            .unwrap_or_else(|| {
                let stem = path.file_stem().and_then(|s| s.to_str()).unwrap_or("rule");
                match idx {
                    Some(i) => format!("{}-{}", stem, i + 1),
                    None => stem.to_string(),
                }
            });

        let raw_language = item
            .get("language")
            .and_then(|v| v.as_str())
            .or_else(|| payload.get("language").and_then(|v| v.as_str()))
            .map(|s| s.to_string())
            .unwrap_or_else(|| config.language.clone());
        let language = scaffold::canonicalize_ast_language(&raw_language)?.to_string();

        // Item -> payload -> default fallback, mirroring the Python project-scan
        // twin (`cli/ast_workflows.py:328-329`: `item.get(...) or payload.get(...)
        // or "warning"` / `or ""`). Empty strings fall through exactly like the
        // Python `or`.
        let severity =
            rule_metadata_string(item, payload, "severity").unwrap_or_else(default_rule_severity);
        let message = rule_metadata_string(item, payload, "message").unwrap_or_default();

        Ok(Some(AstRuleSpec {
            id,
            pattern: members[0].clone(),
            patterns: if members.len() > 1 {
                members
            } else {
                Vec::new()
            },
            severity,
            message,
            language,
        }))
    }

    pub fn discover_files(
        &self,
        _config: &AstProjectConfig,
    ) -> Result<(Vec<String>, HashMap<String, u64>)> {
        use ignore::WalkBuilder;

        let walker = WalkBuilder::new(&self.root_dir)
            .hidden(true)
            .git_ignore(true)
            .parents(true)
            .ignore(true)
            .filter_entry(|e| e.file_name() != ".tg_cache")
            .build();

        let canonical_root = fs::canonicalize(&self.root_dir)?;
        self.discover_files_with(&canonical_root, walker, |path| fs::canonicalize(path))
    }

    pub(super) fn discover_files_with<I, F>(
        &self,
        canonical_root: &Path,
        entries: I,
        canonicalize_fn: F,
    ) -> Result<(Vec<String>, HashMap<String, u64>)>
    where
        I: IntoIterator<Item = std::result::Result<ignore::DirEntry, ignore::Error>>,
        F: Fn(&Path) -> std::io::Result<PathBuf>,
    {
        let mut files = Vec::new();
        let mut dir_meta = HashMap::new();

        for entry_res in entries {
            let entry = entry_res.context("Failed to traverse project directory")?;
            let path = entry.path();
            let Some(ft) = entry.file_type() else {
                continue;
            };
            if ft.is_symlink() {
                continue;
            }
            if ft.is_dir() {
                let mtime = entry.metadata()?.modified()?;
                let ns = mtime.duration_since(SystemTime::UNIX_EPOCH)?.as_nanos() as u64;
                dir_meta.insert(path.to_string_lossy().to_string(), ns);
            } else if ft.is_file() {
                let canon = canonicalize_fn(path).with_context(|| {
                    format!("Failed to canonicalize discovered file {:?}", path)
                })?;
                if canon.starts_with(canonical_root) {
                    files.push(canon.to_string_lossy().into_owned());
                }
            }
        }

        Ok((files, dir_meta))
    }

    pub fn save_cache(&self, data: &ProjectDataV6) -> Result<()> {
        let canonical_root = fs::canonicalize(&self.root_dir)?;
        let mac_key =
            crate::machine_key::derive_domain_mac_key(&canonical_root, b"ast-project-cache-v6")
                .ok_or_else(|| anyhow::anyhow!("machine HMAC key unavailable for AST cache"))?;
        let content = serialize_authenticated_project_cache(data, &mac_key)?;
        let cache_filename = self.cache_filename();
        crate::safe_write::AnchoredDirectory::open(&self.root_dir)?
            .open_or_create_child(std::ffi::OsStr::new(".tg_cache"))?
            .open_or_create_child(std::ffi::OsStr::new("ast"))?
            .target(std::ffi::OsStr::new(&cache_filename))?
            .publish_atomic(&content)
            .map_err(|failure| failure.error)?;
        Ok(())
    }

    pub fn precompute_orchestration_hints(&self, rule_specs: &[AstRuleSpec]) -> serde_json::Value {
        let mut backend_hints = HashMap::new();
        for rule in rule_specs {
            let backend_name = if ast_rule_member_patterns(rule).iter().any(|member| {
                self.select_ast_backend_name_for_pattern(member) == "AstGrepWrapperBackend"
            }) {
                "AstGrepWrapperBackend"
            } else {
                "AstBackend"
            };
            backend_hints.insert(rule.id.clone(), backend_name);
        }
        serde_json::json!({
            "backend_hints": backend_hints
        })
    }

    pub fn discover_tests(
        &self,
        config: &AstProjectConfig,
    ) -> Result<(Vec<serde_json::Value>, HashMap<String, u64>)> {
        let (test_data, meta, _digests) = self.discover_tests_with_digests(config)?;
        Ok((test_data, meta))
    }

    pub(super) fn discover_tests_with_digests(
        &self,
        config: &AstProjectConfig,
    ) -> YamlDiscoveryResult<Vec<serde_json::Value>> {
        let mut test_data = Vec::new();
        let mut meta = HashMap::new();
        let mut digests = HashMap::new();

        for test_dir_rel in &config.test_dirs {
            let Some(test_dir) = self.resolve_optional_subdir(test_dir_rel, "test")? else {
                continue;
            };

            let entries = walkdir::WalkDir::new(&test_dir)
                .into_iter()
                .map(|entry| entry.map_err(anyhow::Error::from));
            let (dir_tests, dir_meta, dir_digests) = self.discover_tests_from_entries(entries)?;
            test_data.extend(dir_tests);
            meta.extend(dir_meta);
            digests.extend(dir_digests);
        }

        Ok((test_data, meta, digests))
    }

    pub(super) fn discover_tests_from_entries<I>(
        &self,
        entries: I,
    ) -> YamlDiscoveryResult<Vec<serde_json::Value>>
    where
        I: IntoIterator<Item = Result<walkdir::DirEntry>>,
    {
        let mut test_data = Vec::new();
        let mut meta = HashMap::new();
        let mut digests = HashMap::new();

        for entry_res in entries {
            let entry = entry_res.context("Failed to traverse test directory")?;
            if !entry.file_type().is_file() {
                continue;
            }
            let path = entry.path();
            let ext = path.extension().and_then(|s| s.to_str()).unwrap_or("");
            if ext != "yml" && ext != "yaml" {
                continue;
            }

            let (content, ns, sha256) = read_confined_yaml_under_root(&self.root_dir, path)?;
            let key = path.to_string_lossy().to_string();
            meta.insert(key.clone(), ns);
            digests.insert(key, sha256);

            let payload: serde_yaml::Value = serde_yaml::from_str(&content)?;

            let raw_cases = payload
                .get("tests")
                .and_then(|v| v.as_sequence())
                .cloned()
                .unwrap_or_else(|| {
                    if payload.is_mapping() {
                        vec![payload.clone()]
                    } else {
                        Vec::new()
                    }
                });

            let mut cases: Vec<serde_json::Value> = Vec::with_capacity(raw_cases.len());
            for raw_case in &raw_cases {
                let value = serde_json::to_value(raw_case).with_context(|| {
                    format!(
                        "failed to convert YAML test case to JSON in {}",
                        path.display()
                    )
                })?;
                if value.is_object() {
                    cases.push(value);
                }
            }

            test_data.push(serde_json::json!({
                "file": path.to_string_lossy().to_string(),
                "stem": path.file_stem().and_then(|s| s.to_str()).unwrap_or("test"),
                "cases": cases,
            }));
        }

        Ok((test_data, meta, digests))
    }

    pub fn load_project_data(&self) -> Result<ProjectDataV6> {
        self.load_project_data_with(
            |cfg| self.discover_rules_with_digests(cfg),
            |cfg| self.discover_tests_with_digests(cfg),
            |cfg| self.discover_files(cfg),
        )
    }

    pub(super) fn load_project_data_with<FR, FT, FF>(
        &self,
        discover_rules_fn: FR,
        discover_tests_fn: FT,
        discover_files_fn: FF,
    ) -> Result<ProjectDataV6>
    where
        FR: FnOnce(&AstProjectConfig) -> YamlDiscoveryResult<Vec<AstRuleSpec>>,
        FT: FnOnce(&AstProjectConfig) -> YamlDiscoveryResult<Vec<serde_json::Value>>,
        FF: FnOnce(&AstProjectConfig) -> Result<(Vec<String>, HashMap<String, u64>)>,
    {
        if let Some(cached) = self.load_cache().ok().flatten() {
            return Ok(cached);
        }

        let (config, config_path, config_sha256) = self.load_config_with_identity()?;
        let (rule_specs, rule_files_meta, rule_file_sha256) = discover_rules_fn(&config)?;
        let (test_data, test_files_meta, test_file_sha256) = discover_tests_fn(&config)?;
        let (candidate_files, tree_dirs_meta) = discover_files_fn(&config)?;

        let orchestration_hints = self.precompute_orchestration_hints(&rule_specs);

        let data = ProjectDataV6 {
            project_cfg: serde_json::to_value(&config)?,
            rule_specs,
            candidate_files,
            test_data,
            orchestration_hints,
            validation_metadata: ValidationMetadata {
                rule_files: rule_files_meta,
                test_files: test_files_meta,
                tree_dirs: tree_dirs_meta,
                rule_file_sha256,
                test_file_sha256,
            },
            cache_schema_version: PROJECT_DATA_V6_SCHEMA_VERSION,
            config_path,
            config_sha256,
        };

        self.save_cache(&data)?;
        Ok(data)
    }

    pub fn select_ast_backend_name_for_pattern(&self, pattern: &str) -> &str {
        let stripped = pattern.trim();
        if stripped.is_empty() {
            return "AstGrepWrapperBackend";
        }

        let is_native = if stripped.starts_with('(') {
            true
        } else {
            let mut chars = stripped.chars();
            if let Some(first) = chars.next() {
                if first.is_ascii_alphabetic() || first == '_' {
                    chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
                } else {
                    false
                }
            } else {
                false
            }
        };

        if is_native {
            "AstBackend"
        } else {
            "AstGrepWrapperBackend"
        }
    }

    pub fn extract_rule_pattern(&self, item: &serde_yaml::Value) -> Option<String> {
        self.extract_rule_member_patterns(item)
            .map(|mut members| members.swap_remove(0))
    }

    /// Extract the member patterns of a rule item (M16).
    ///
    /// Supported shapes, matching ast-grep rule YAML as the Python project-scan
    /// twin consumes it:
    /// - a flat `pattern:` STRING,
    /// - a `pattern:` LIST of strings,
    /// - a `rule:` mapping whose `pattern` is a string,
    /// - a `rule:` mapping whose `any:` sequence lists sub-rules (each
    ///   sub-rule's `pattern` string, or its nested `rule.pattern` string).
    ///
    /// A composite member that does not carry exactly one extractable pattern
    /// fails the WHOLE rule closed (None) rather than under-matching. `all:` /
    /// `not:` composite bodies require same-node intersection semantics the
    /// native per-pattern matcher cannot express; they also return None, which
    /// keeps them dropped exactly as the Python twin drops them.
    pub fn extract_rule_member_patterns(&self, item: &serde_yaml::Value) -> Option<Vec<String>> {
        if let Some(p) = item.get("pattern") {
            if let Some(s) = p.as_str() {
                let trimmed = s.trim();
                if !trimmed.is_empty() {
                    return Some(vec![trimmed.to_string()]);
                }
            } else if let Some(seq) = p.as_sequence() {
                return collect_pattern_strings(seq);
            }
        }
        if let Some(rule) = item.get("rule").and_then(|v| v.as_mapping()) {
            if let Some(s) = rule
                .get(serde_yaml::Value::String("pattern".to_string()))
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
            {
                let trimmed = s.trim();
                return Some(vec![trimmed.to_string()]);
            }
            if let Some(any_seq) = rule
                .get(serde_yaml::Value::String("any".to_string()))
                .and_then(|v| v.as_sequence())
            {
                return collect_any_member_patterns(any_seq);
            }
        }
        None
    }

    pub fn extract_rule_pattern_json(&self, item: &serde_json::Value) -> Option<String> {
        self.extract_rule_member_patterns_json(item)
            .map(|mut members| members.swap_remove(0))
    }

    pub fn extract_rule_member_patterns_json(
        &self,
        item: &serde_json::Value,
    ) -> Option<Vec<String>> {
        if let Some(p) = item.get("pattern") {
            if let Some(s) = p.as_str() {
                let trimmed = s.trim();
                if !trimmed.is_empty() {
                    return Some(vec![trimmed.to_string()]);
                }
            } else if let Some(arr) = p.as_array() {
                return collect_pattern_strings_json(arr);
            }
        }
        if let Some(rule) = item.get("rule").and_then(|v| v.as_object()) {
            if let Some(s) = rule
                .get("pattern")
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
            {
                return Some(vec![s.trim().to_string()]);
            }
            if let Some(any_arr) = rule.get("any").and_then(|v| v.as_array()) {
                return collect_any_member_patterns_json(any_arr);
            }
        }
        None
    }

    pub fn normalize_string_list(&self, val: Option<&serde_json::Value>) -> Vec<String> {
        match val {
            Some(serde_json::Value::String(s)) => vec![s.clone()],
            Some(serde_json::Value::Array(arr)) => arr
                .iter()
                .filter_map(|v| v.as_str().map(|s| s.to_string()))
                .collect(),
            _ => Vec::new(),
        }
    }
}

/// Item -> payload metadata fallback mirroring the Python project-scan twin:
/// `str(item.get(key) or payload.get(key) or "warning" / "")`. Python converts
/// TRUTHY scalars with str(): `"high"` -> `"high"`, `5` -> `"5"`, `true` ->
/// `"True"`; falsy values (`""`, `0`, `0.0`, `false`, `null`) fall through to
/// the payload and then the default — reproduced here. Structural values
/// (sequences/mappings) are FAILED CLOSED (treated as unresolvable, so the
/// default wins) instead of being repr-converted like Python's str(); a
/// severity/message that is a list is malformed input and the safe direction
/// is the default.
fn rule_metadata_string(
    item: &serde_yaml::Value,
    payload: &serde_yaml::Value,
    key: &str,
) -> Option<String> {
    rule_metadata_scalar_string(item.get(key))
        .or_else(|| rule_metadata_scalar_string(payload.get(key)))
}

/// Truthy-scalar conversion for a single YAML value (see `rule_metadata_string`).
/// Non-finite floats are special-cased to Python's `str(float)` spellings
/// (`nan` / `inf` / `-inf`) instead of serde_yaml's `.nan` / `.inf` / `-.inf`
/// (F3); all are truthy in Python like here.
fn rule_metadata_scalar_string(value: Option<&serde_yaml::Value>) -> Option<String> {
    let value = value?;
    match value {
        serde_yaml::Value::String(s) if !s.is_empty() => Some(s.clone()),
        serde_yaml::Value::Bool(true) => Some("True".to_string()),
        serde_yaml::Value::Bool(false) => None,
        serde_yaml::Value::Number(n) => {
            if let Some(f) = n.as_f64() {
                if f.is_nan() {
                    return Some("nan".to_string());
                }
                if f.is_infinite() {
                    return Some(if f.is_sign_negative() {
                        "-inf".to_string()
                    } else {
                        "inf".to_string()
                    });
                }
                let truthy = f != 0.0;
                return truthy.then(|| n.to_string());
            }
            let truthy = n
                .as_i64()
                .map(|i| i != 0)
                .or_else(|| n.as_u64().map(|u| u != 0))
                .unwrap_or(true);
            truthy.then(|| n.to_string())
        }
        _ => None,
    }
}

/// Collect non-empty trimmed strings from a `pattern:` LIST. A member that is
/// not a non-empty string fails the whole rule closed (None).
fn collect_pattern_strings(seq: &[serde_yaml::Value]) -> Option<Vec<String>> {
    let mut out = Vec::with_capacity(seq.len());
    for v in seq {
        let trimmed = v.as_str()?.trim();
        if trimmed.is_empty() {
            return None;
        }
        out.push(trimmed.to_string());
    }
    if out.is_empty() {
        return None;
    }
    Some(out)
}

/// Collect member patterns from a `rule: { any: [...] }` sequence. Each member
/// must carry exactly one extractable pattern (string `pattern` or nested
/// `rule.pattern`); a member that cannot (e.g. an `all:`/`not:` body) fails the
/// whole rule closed rather than under-matching.
fn collect_any_member_patterns(any_seq: &[serde_yaml::Value]) -> Option<Vec<String>> {
    let mut out = Vec::with_capacity(any_seq.len());
    for member in any_seq {
        let m = member.as_mapping()?;
        let pattern_value = m
            .get(serde_yaml::Value::String("pattern".to_string()))
            .and_then(|v| v.as_str())
            .or_else(|| {
                m.get(serde_yaml::Value::String("rule".to_string()))
                    .and_then(|v| v.as_mapping())
                    .and_then(|r| r.get(serde_yaml::Value::String("pattern".to_string())))
                    .and_then(|v| v.as_str())
            });
        let trimmed = pattern_value?.trim();
        if trimmed.is_empty() {
            return None;
        }
        out.push(trimmed.to_string());
    }
    if out.is_empty() {
        return None;
    }
    Some(out)
}

fn collect_pattern_strings_json(arr: &[serde_json::Value]) -> Option<Vec<String>> {
    let mut out = Vec::with_capacity(arr.len());
    for v in arr {
        let trimmed = v.as_str()?.trim();
        if trimmed.is_empty() {
            return None;
        }
        out.push(trimmed.to_string());
    }
    (!out.is_empty()).then_some(out)
}

fn collect_any_member_patterns_json(any_arr: &[serde_json::Value]) -> Option<Vec<String>> {
    let mut out = Vec::with_capacity(any_arr.len());
    for member in any_arr {
        let m = member.as_object()?;
        let pattern_value = m.get("pattern").and_then(|v| v.as_str()).or_else(|| {
            m.get("rule")
                .and_then(|v| v.as_object())
                .and_then(|r| r.get("pattern"))
                .and_then(|v| v.as_str())
        });
        let trimmed = pattern_value?.trim();
        if trimmed.is_empty() {
            return None;
        }
        out.push(trimmed.to_string());
    }
    (!out.is_empty()).then_some(out)
}

const MAX_CONFINED_YAML_BYTES: u64 = 16 * 1024 * 1024;

pub(super) fn read_confined_yaml_under_root(
    root_dir: &Path,
    path: &Path,
) -> Result<(String, u64, String)> {
    use sha2::{Digest, Sha256};
    use std::io::Read as _;
    use std::path::Component;

    let canonical_root = fs::canonicalize(root_dir)
        .with_context(|| format!("Failed to canonicalize project root {}", root_dir.display()))?;
    let clean_root = PathBuf::from(crate::clean_windows_extended_path(&canonical_root));

    let rel = if path.is_absolute() {
        let clean_path = PathBuf::from(crate::clean_windows_extended_path(path));
        clean_path
            .strip_prefix(&clean_root)
            .or_else(|_| path.strip_prefix(&canonical_root))
            .or_else(|_| path.strip_prefix(root_dir))
            .map(Path::to_path_buf)
            .map_err(|_| {
                anyhow::anyhow!(
                    "Refusing YAML read outside project root {}: {}",
                    canonical_root.display(),
                    path.display()
                )
            })?
    } else {
        path.to_path_buf()
    };

    let mut normal_parts: Vec<&std::ffi::OsStr> = Vec::new();
    for component in rel.components() {
        match component {
            Component::Normal(part) => normal_parts.push(part),
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                anyhow::bail!(
                    "Refusing escaping YAML path under project root {}: {}",
                    canonical_root.display(),
                    path.display()
                );
            }
        }
    }
    let Some((file_name, parent_parts)) = normal_parts.split_last() else {
        anyhow::bail!(
            "Refusing empty YAML file path under {}",
            canonical_root.display()
        );
    };

    let mut dir = crate::safe_write::AnchoredDirectory::open(&canonical_root)?;
    for part in parent_parts {
        dir = dir.open_child(part).with_context(|| {
            format!(
                "Refusing symlink/junction or inaccessible parent directory while reading {}",
                path.display()
            )
        })?;
    }
    let file = dir.open_regular_file(file_name).with_context(|| {
        format!(
            "Refusing symlink/non-regular or inaccessible YAML file {}",
            path.display()
        )
    })?;
    let meta = file
        .metadata()
        .with_context(|| format!("Failed to stat opened YAML file {}", path.display()))?;
    let mtime_ns = meta
        .modified()?
        .duration_since(SystemTime::UNIX_EPOCH)?
        .as_nanos() as u64;
    let mut bytes = Vec::new();
    file.take(MAX_CONFINED_YAML_BYTES + 1)
        .read_to_end(&mut bytes)
        .with_context(|| format!("Failed to read YAML file {}", path.display()))?;
    if bytes.len() as u64 > MAX_CONFINED_YAML_BYTES {
        anyhow::bail!(
            "YAML file exceeds {MAX_CONFINED_YAML_BYTES} byte limit: {}",
            path.display()
        );
    }
    let sha256 = format!("{:x}", Sha256::digest(&bytes));
    let content = String::from_utf8(bytes)
        .with_context(|| format!("Invalid UTF-8 in YAML file {}", path.display()))?;
    Ok((content, mtime_ns, sha256))
}

/// The member patterns a rule must be matched against. For a composite rule
/// (`patterns` non-empty) the members are authoritative and `pattern` is the
/// first member; a single-pattern rule yields exactly one member.
pub(super) fn ast_rule_member_patterns(rule: &AstRuleSpec) -> Vec<String> {
    if rule.patterns.is_empty() {
        vec![rule.pattern.clone()]
    } else {
        rule.patterns.clone()
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
struct AuthenticatedProjectCache {
    #[serde(flatten)]
    payload: ProjectDataV6,
    cache_mac_hex: String,
}

fn canonicalize_json_value(value: serde_json::Value) -> serde_json::Value {
    match value {
        serde_json::Value::Object(map) => {
            let mut sorted: std::collections::BTreeMap<String, serde_json::Value> =
                std::collections::BTreeMap::new();
            for (k, v) in map {
                sorted.insert(k, canonicalize_json_value(v));
            }
            let mut out = serde_json::Map::new();
            for (k, v) in sorted {
                out.insert(k, v);
            }
            serde_json::Value::Object(out)
        }
        serde_json::Value::Array(items) => {
            serde_json::Value::Array(items.into_iter().map(canonicalize_json_value).collect())
        }
        other => other,
    }
}

fn canonical_project_cache_bytes(data: &ProjectDataV6) -> Result<Vec<u8>> {
    let value = canonicalize_json_value(serde_json::to_value(data)?);
    Ok(serde_json::to_vec(&value)?)
}

fn serialize_authenticated_project_cache(
    data: &ProjectDataV6,
    mac_key: &[u8; 32],
) -> Result<Vec<u8>> {
    use hmac::{Hmac, Mac};
    use sha2::Sha256;

    let payload_bytes = canonical_project_cache_bytes(data)?;
    let mut mac =
        Hmac::<Sha256>::new_from_slice(mac_key).map_err(|_| anyhow::anyhow!("invalid MAC key"))?;
    mac.update(&payload_bytes);
    let tag = mac.finalize().into_bytes();
    let mut cache_mac_hex = String::with_capacity(64);
    for byte in tag {
        use std::fmt::Write as _;
        let _ = write!(&mut cache_mac_hex, "{byte:02x}");
    }
    let envelope = AuthenticatedProjectCache {
        payload: data.clone(),
        cache_mac_hex,
    };
    Ok(serde_json::to_vec_pretty(&envelope)?)
}

fn verify_authenticated_project_cache(content: &[u8], mac_key: &[u8; 32]) -> Option<ProjectDataV6> {
    use hmac::{Hmac, Mac};
    use sha2::Sha256;

    let envelope: AuthenticatedProjectCache = serde_json::from_slice(content).ok()?;
    let encoded = envelope.cache_mac_hex.as_bytes();
    if encoded.len() != 64 || !envelope.cache_mac_hex.is_ascii() {
        return None;
    }
    let mut expected = [0u8; 32];
    for (idx, pair) in encoded.chunks_exact(2).enumerate() {
        let hi = match pair[0] {
            b'0'..=b'9' => pair[0] - b'0',
            b'a'..=b'f' => pair[0] - b'a' + 10,
            _ => return None,
        };
        let lo = match pair[1] {
            b'0'..=b'9' => pair[1] - b'0',
            b'a'..=b'f' => pair[1] - b'a' + 10,
            _ => return None,
        };
        expected[idx] = (hi << 4) | lo;
    }
    let payload_bytes = canonical_project_cache_bytes(&envelope.payload).ok()?;
    let mut mac = Hmac::<Sha256>::new_from_slice(mac_key).ok()?;
    mac.update(&payload_bytes);
    mac.verify_slice(&expected).ok()?;
    Some(envelope.payload)
}

#[cfg(test)]
mod confined_yaml_tests {
    use super::*;
    use tempfile::tempdir;

    fn swap_dir_with_external_link(target: &Path, outside: &Path) -> bool {
        fs::remove_dir_all(target).unwrap();
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(outside, target).is_ok()
        }
        #[cfg(windows)]
        {
            std::process::Command::new("cmd")
                .args([
                    "/c",
                    "mklink",
                    "/J",
                    &target.to_string_lossy(),
                    &outside.to_string_lossy(),
                ])
                .output()
                .is_ok_and(|o| o.status.success())
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (target, outside);
            false
        }
    }

    fn cleanup_external_link(target: &Path) {
        #[cfg(windows)]
        let _ = std::process::Command::new("cmd")
            .args(["/c", "rmdir", &target.to_string_lossy()])
            .output();
        #[cfg(unix)]
        let _ = fs::remove_file(target);
    }

    #[test]
    fn discover_rules_and_tests_from_entries_refuse_post_enumeration_parent_swap() {
        let dir = tempdir().unwrap();
        let outside = dir.path().join("outside");
        fs::create_dir(&outside).unwrap();
        fs::write(
            outside.join("r1.yml"),
            "id: escaped-rule\nlanguage: python\npattern: secret(x)\n",
        )
        .unwrap();
        fs::write(
            outside.join("t1.yml"),
            "id: escaped-test\nruleId: escaped-rule\ninvalid:\n  - secret(1)\n",
        )
        .unwrap();

        let repo = dir.path().join("repo");
        fs::create_dir_all(repo.join("rules")).unwrap();
        fs::create_dir_all(repo.join("tests")).unwrap();
        let cfg_path = repo.join("sgconfig.yml");
        fs::write(
            &cfg_path,
            "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
        )
        .unwrap();
        fs::write(
            repo.join("rules/r1.yml"),
            "id: r1\nlanguage: python\npattern: alpha\n",
        )
        .unwrap();
        fs::write(
            repo.join("tests/t1.yml"),
            "id: t1\nruleId: r1\ninvalid:\n  - alpha\n",
        )
        .unwrap();

        let orch = AstWorkflowOrchestrator::new_from(None, &repo).unwrap();
        let cfg = orch.load_config().unwrap();
        let rule_entries: Vec<_> = walkdir::WalkDir::new(repo.join("rules"))
            .into_iter()
            .map(|e| e.map_err(anyhow::Error::from))
            .collect();
        let test_entries: Vec<_> = walkdir::WalkDir::new(repo.join("tests"))
            .into_iter()
            .map(|e| e.map_err(anyhow::Error::from))
            .collect();

        if !swap_dir_with_external_link(&repo.join("rules"), &outside) {
            return;
        }
        let rule_err = orch
            .discover_rules_from_entries(&cfg, rule_entries)
            .expect_err("discover_rules_from_entries must refuse swapped parent link");
        cleanup_external_link(&repo.join("rules"));
        assert!(format!("{rule_err:#}").contains("Refusing"));

        if !swap_dir_with_external_link(&repo.join("tests"), &outside) {
            return;
        }
        let test_err = orch
            .discover_tests_from_entries(test_entries)
            .expect_err("discover_tests_from_entries must refuse swapped parent link");
        cleanup_external_link(&repo.join("tests"));
        assert!(format!("{test_err:#}").contains("Refusing"));
    }

    #[test]
    fn validate_cached_yaml_entries_refuses_in_root_link_without_canonicalize_erasure() {
        use sha2::{Digest, Sha256};

        let dir = tempdir().unwrap();
        let repo = dir.path();
        fs::create_dir_all(repo.join("rules/sub")).unwrap();
        fs::create_dir_all(repo.join("rules/other_sub")).unwrap();
        fs::write(
            repo.join("sgconfig.yml"),
            "ruleDirs: [rules]\nlanguage: python\n",
        )
        .unwrap();
        let sub_rule = repo.join("rules/sub/r1.yml");
        let other_rule = repo.join("rules/other_sub/r1.yml");
        let content = "id: r1\nlanguage: python\npattern: alpha\n";
        fs::write(&sub_rule, content).unwrap();
        fs::write(&other_rule, content).unwrap();
        let mtime = fs::metadata(&sub_rule).unwrap().modified().unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&other_rule)
            .unwrap()
            .set_modified(mtime)
            .unwrap();

        let orch = AstWorkflowOrchestrator::new_from(None, repo).unwrap();
        let canonical_root = fs::canonicalize(repo).unwrap();
        let ns = mtime
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap()
            .as_nanos() as u64;
        let sha256 = format!("{:x}", Sha256::digest(content.as_bytes()));
        let key = fs::canonicalize(&sub_rule)
            .unwrap()
            .to_string_lossy()
            .to_string();
        let recorded_mtimes = HashMap::from([(key.clone(), ns)]);
        let recorded_sha256 = HashMap::from([(key, sha256)]);

        assert!(orch.validate_cached_yaml_entries(
            &canonical_root,
            &recorded_mtimes,
            &recorded_sha256
        ));

        fs::remove_file(&sub_rule).unwrap();
        #[cfg(unix)]
        let linked = std::os::unix::fs::symlink(&other_rule, &sub_rule).is_ok();
        #[cfg(windows)]
        let linked = match std::os::windows::fs::symlink_file(&other_rule, &sub_rule) {
            Ok(()) => true,
            Err(err) if err.raw_os_error() == Some(1314) => {
                swap_dir_with_external_link(&repo.join("rules/sub"), &repo.join("rules/other_sub"))
            }
            Err(err) => panic!("unexpected symlink error: {err}"),
        };
        if !linked {
            return;
        }
        let valid =
            orch.validate_cached_yaml_entries(&canonical_root, &recorded_mtimes, &recorded_sha256);
        cleanup_external_link(&repo.join("rules/sub"));
        assert!(
            !valid,
            "validate_cached_yaml_entries must refuse in-root symlink/junction before canonicalizing"
        );
    }

    #[test]
    fn normalize_yaml_rel_key_preserves_case_distinct_filenames_on_all_platforms() {
        let dir = tempdir().unwrap();
        let orch = AstWorkflowOrchestrator {
            root_dir: dir.path().to_path_buf(),
            config_path: dir.path().join("sgconfig.yml"),
        };
        let root = fs::canonicalize(dir.path()).unwrap();
        let norm = |p: &str| orch.normalize_yaml_rel_key(Path::new(p), &root).unwrap();
        let (lower, upper) = (norm("rules/r1.yml"), norm("rules/R1.yml"));
        assert_ne!(lower, upper);
        let rec = ["rules/r1.yml".to_string(), "rules/R1.yml".to_string()];
        let keys = orch
            .normalize_recorded_yaml_keys(rec.iter(), &root)
            .unwrap();
        assert_eq!(keys.len(), 2);
        let root_str = crate::clean_windows_extended_path(&root);
        let mixed = if cfg!(windows) && root_str != root_str.to_lowercase() {
            root_str.to_lowercase()
        } else if cfg!(windows) {
            root_str.to_uppercase()
        } else {
            root_str
        };
        let stripped = orch
            .normalize_yaml_rel_key(&PathBuf::from(mixed).join("rules/R1.yml"), &root)
            .unwrap();
        assert_eq!(stripped, upper);
        assert_ne!(stripped, lower);
    }
}
