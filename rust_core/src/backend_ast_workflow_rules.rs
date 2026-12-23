use super::orchestrator::read_confined_yaml_under_root;
use super::ProjectDataV6;
use anyhow::Result;
use std::collections::HashSet;
use std::path::Path;

pub(super) fn empty_rule_ids(root_dir: &Path, data: &ProjectDataV6) -> Result<HashSet<String>> {
    let mut ids = HashSet::new();
    for path in data.validation_metadata.rule_files.keys() {
        let (content, _, _) = read_confined_yaml_under_root(root_dir, Path::new(path))?;
        let Ok(mut payload) = serde_yaml::from_str::<serde_yaml::Value>(&content) else {
            continue;
        };
        if super::apply_yaml_merges_deep(&mut payload, super::YAML_MERGE_MAX_DEPTH).is_err() {
            continue;
        }
        let items = payload
            .get("rules")
            .and_then(serde_yaml::Value::as_sequence)
            .cloned()
            .unwrap_or_else(|| vec![payload.clone()]);
        for (idx, item) in items.iter().enumerate() {
            let direct = item.get("pattern").and_then(serde_yaml::Value::as_str);
            let nested = item
                .get("rule")
                .and_then(|rule| rule.get("pattern"))
                .and_then(serde_yaml::Value::as_str);
            if !direct
                .or(nested)
                .is_some_and(|pattern| pattern.trim().is_empty())
            {
                continue;
            }
            let fallback_id = Path::new(path)
                .file_stem()
                .and_then(|stem| stem.to_str())
                .unwrap_or("rule");
            let id = item
                .get("id")
                .and_then(serde_yaml::Value::as_str)
                .map(str::to_string)
                .unwrap_or_else(|| {
                    if payload.get("rules").is_some() {
                        format!("{fallback_id}-{}", idx + 1)
                    } else {
                        fallback_id.to_string()
                    }
                });
            ids.insert(id);
        }
    }
    Ok(ids)
}

fn yaml_key(k: &str) -> serde_yaml::Value {
    serde_yaml::Value::String(k.to_string())
}

fn reject_any_member_constraints_yaml(any_seq: &[serde_yaml::Value], rule_id: &str) -> Result<()> {
    for member in any_seq {
        let Some(m) = member.as_mapping() else {
            continue;
        };
        if m.contains_key(yaml_key("pattern")) && m.len() > 1 {
            anyhow::bail!("Rule '{rule_id}' uses unsupported constraints in rule.any member");
        }
        if let Some(inner) = m.get(yaml_key("rule")) {
            if m.len() > 1 {
                anyhow::bail!("Rule '{rule_id}' uses unsupported constraints in rule.any member");
            }
            if let Some(r) = inner.as_mapping() {
                if (r.contains_key(yaml_key("pattern")) && r.len() > 1)
                    || (!r.contains_key(yaml_key("pattern")) && !r.is_empty())
                {
                    anyhow::bail!(
                        "Rule '{rule_id}' uses unsupported constraints in rule.any nested rule"
                    );
                }
            }
        }
    }
    Ok(())
}

pub(super) fn reject_constrained_rule_yaml(item: &serde_yaml::Value, rule_id: &str) -> Result<()> {
    if item.get("constraints").is_some() {
        anyhow::bail!("Rule '{rule_id}' uses unsupported top-level constraints");
    }
    if item.get("pattern").is_some() && item.get("rule").is_some() {
        anyhow::bail!("Rule '{rule_id}' combines pattern with rule constraints");
    }
    if let Some(rule) = item.get("rule").and_then(serde_yaml::Value::as_mapping) {
        if rule.contains_key(yaml_key("pattern")) && rule.len() > 1 {
            anyhow::bail!("Rule '{rule_id}' uses unsupported constraints alongside rule.pattern");
        }
        if let Some(any_val) = rule.get(yaml_key("any")) {
            if rule.len() > 1 {
                anyhow::bail!("Rule '{rule_id}' uses unsupported constraints alongside rule.any");
            }
            if let Some(any_seq) = any_val.as_sequence() {
                reject_any_member_constraints_yaml(any_seq, rule_id)?;
            }
        }
    }
    Ok(())
}

pub(super) fn reject_constrained_rule_json(item: &serde_json::Value, rule_id: &str) -> Result<()> {
    if item.get("constraints").is_some() {
        anyhow::bail!("Rule '{rule_id}' uses unsupported top-level constraints");
    }
    if item.get("pattern").is_some() && item.get("rule").is_some() {
        anyhow::bail!("Rule '{rule_id}' combines pattern with rule constraints");
    }
    if let Some(rule) = item.get("rule").and_then(serde_json::Value::as_object) {
        if rule.contains_key("pattern") && rule.len() > 1 {
            anyhow::bail!("Rule '{rule_id}' uses unsupported constraints alongside rule.pattern");
        }
        if let Some(any_val) = rule.get("any") {
            if rule.len() > 1 {
                anyhow::bail!("Rule '{rule_id}' uses unsupported constraints alongside rule.any");
            }
            if let Some(any_arr) = any_val.as_array() {
                for member in any_arr {
                    let Some(m) = member.as_object() else {
                        continue;
                    };
                    if m.contains_key("pattern") && m.len() > 1 {
                        anyhow::bail!(
                            "Rule '{rule_id}' uses unsupported constraints in rule.any member"
                        );
                    }
                    if let Some(inner) = m.get("rule") {
                        if m.len() > 1 {
                            anyhow::bail!(
                                "Rule '{rule_id}' uses unsupported constraints in rule.any member"
                            );
                        }
                        if let Some(r) = inner.as_object() {
                            if (r.contains_key("pattern") && r.len() > 1)
                                || (!r.contains_key("pattern") && !r.is_empty())
                            {
                                anyhow::bail!(
                                    "Rule '{rule_id}' uses unsupported constraints in rule.any nested rule"
                                );
                            }
                        }
                    }
                }
            }
        }
    }
    Ok(())
}

pub(super) fn yaml_member_patterns_checked(
    item: &serde_yaml::Value,
    any_collector: fn(&[serde_yaml::Value]) -> Option<Vec<String>>,
    pat_collector: fn(&[serde_yaml::Value]) -> Option<Vec<String>>,
) -> Option<Vec<String>> {
    if item.get("constraints").is_some()
        || (item.get("pattern").is_some() && item.get("rule").is_some())
    {
        return None;
    }
    if let Some(p) = item.get("pattern") {
        if let Some(s) = p.as_str() {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                return Some(vec![trimmed.to_string()]);
            }
        } else if let Some(seq) = p.as_sequence() {
            return pat_collector(seq);
        }
    }
    if let Some(rule) = item.get("rule").and_then(|v| v.as_mapping()) {
        if rule.len() != 1 {
            return None;
        }
        if let Some(s) = rule
            .get(yaml_key("pattern"))
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty())
        {
            return Some(vec![s.trim().to_string()]);
        }
        if let Some(any_seq) = rule.get(yaml_key("any")).and_then(|v| v.as_sequence()) {
            return any_collector(any_seq);
        }
    }
    None
}

pub(super) fn json_member_patterns_checked(
    item: &serde_json::Value,
    any_collector: fn(&[serde_json::Value]) -> Option<Vec<String>>,
    pat_collector: fn(&[serde_json::Value]) -> Option<Vec<String>>,
) -> Option<Vec<String>> {
    if item.get("constraints").is_some()
        || (item.get("pattern").is_some() && item.get("rule").is_some())
    {
        return None;
    }
    if let Some(p) = item.get("pattern") {
        if let Some(s) = p.as_str() {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                return Some(vec![trimmed.to_string()]);
            }
        } else if let Some(arr) = p.as_array() {
            return pat_collector(arr);
        }
    }
    if let Some(rule) = item.get("rule").and_then(|v| v.as_object()) {
        if rule.len() != 1 {
            return None;
        }
        if let Some(s) = rule
            .get("pattern")
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty())
        {
            return Some(vec![s.trim().to_string()]);
        }
        if let Some(any_arr) = rule.get("any").and_then(|v| v.as_array()) {
            return any_collector(any_arr);
        }
    }
    None
}
