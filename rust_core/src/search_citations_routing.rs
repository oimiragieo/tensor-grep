use std::ffi::OsString;

use crate::search_flag_registry::{
    raw_args_contain_any_flag, search_args_contain_any_flag, token_takes_next_search_arg,
};

pub(crate) fn search_citations_flag_conflicts(
    normalized_search_flag_tokens: Option<Vec<String>>,
) -> bool {
    let Some(args) = normalized_search_flag_tokens else {
        return false;
    };
    if !search_args_contain_any_flag(&args, &["--citations"]) {
        return false;
    }
    if search_args_contain_any_flag(&args, &["--ndjson"]) {
        return true;
    }
    explicit_rg_format_requested(&args)
}

pub(crate) fn search_invocation_requests_citations(
    raw_args: &[OsString],
    normalized_search_flag_tokens: Option<Vec<String>>,
) -> bool {
    if !raw_args_contain_any_flag(raw_args, &["--citations"]) {
        return false;
    }
    normalized_search_flag_tokens
        .is_some_and(|args| search_args_contain_any_flag(&args, &["--citations"]))
}

pub(crate) fn explicit_rg_format_requested(args: &[String]) -> bool {
    let mut last: Option<&str> = None;
    let mut index = 0usize;
    while index < args.len() {
        let token = args[index].as_str();
        if token == "--" {
            break;
        }
        if token == "--format" {
            index += 1;
            last = args.get(index).map(String::as_str);
            index += 1;
            continue;
        }
        if let Some(value) = token.strip_prefix("--format=") {
            last = Some(value);
            index += 1;
            continue;
        }
        if token_takes_next_search_arg(token) {
            index += 2;
            continue;
        }
        index += 1;
    }
    last == Some("rg")
}

#[cfg(test)]
mod tests {
    use super::explicit_rg_format_requested;

    fn args(values: &[&str]) -> Vec<String> {
        values.iter().map(|s| (*s).to_string()).collect()
    }

    #[test]
    fn explicit_rg_format_uses_last_wins() {
        assert!(explicit_rg_format_requested(&args(&[
            "--format", "json", "--format", "rg"
        ])));
        assert!(!explicit_rg_format_requested(&args(&[
            "--format", "rg", "--format", "json"
        ])));
        assert!(explicit_rg_format_requested(&args(&[
            "--format=json",
            "--format=rg"
        ])));
        assert!(!explicit_rg_format_requested(&args(&[
            "--format=rg",
            "--format=json"
        ])));
        assert!(!explicit_rg_format_requested(&args(&[
            "--format", "rg", "--format"
        ])));
    }
}
