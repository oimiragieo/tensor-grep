//! Fills a rewrite template.
//!
//! ast-grep's own replacer counts indentation in spaces only and re-indents every following line,
//! so it breaks tab-indented code and changes the text of multi-line strings.
use super::*;
use ast_grep_core::tree_sitter::StrDoc;

/// The variables of a template: byte range and name, `$NAME` or `$$$NAME`.
fn template_vars(template: &str) -> Vec<(Range<usize>, &str)> {
    let mut vars = Vec::new();
    let mut at = 0;
    while let Some(found) = template[at..].find('$') {
        let start = at + found;
        let rest = &template[start..];
        let sigils = rest.bytes().take(3).take_while(|b| *b == b'$').count();
        let len = rest[sigils..]
            .bytes()
            .take_while(|b| matches!(b, b'A'..=b'Z' | b'_' | b'0'..=b'9'))
            .count();
        if len == 0 {
            at = start + 1;
            continue;
        }
        at = start + sigils + len;
        vars.push((start..at, &template[start + sigils..at]));
    }
    vars
}

/// A variable that the pattern does not capture would silently become nothing.
pub(super) fn ensure_template_vars_captured(pattern: &Pattern, template: &str) -> Result<()> {
    let captured = pattern.defined_vars();
    for (range, name) in template_vars(template) {
        if !captured.contains(name) {
            anyhow::bail!(
                "Invalid rewrite: the pattern does not capture `{}`, so it would be replaced by nothing",
                &template[range]
            );
        }
    }
    Ok(())
}

/// The whitespace that starts the line of `offset`.
fn line_indent(text: &str, offset: usize) -> &str {
    let line = &text[text[..offset].rfind('\n').map_or(0, |at| at + 1)..offset];
    &line[..line.len() - line.trim_start_matches([' ', '\t']).len()]
}

pub(super) fn render_replacement(
    source: &str,
    matched: &NodeMatch<'_, StrDoc<SupportLang>>,
    template: &str,
) -> String {
    let env = matched.get_env();
    let range = matched.range();
    let match_indent = line_indent(source, range.start);
    // Lines that start in here are text, not code. A heredoc's text starts with its first line.
    let texts: Vec<Range<usize>> = if source[range].contains('\n') {
        matched
            .dfs()
            .filter_map(|node| {
                let (kind, range) = (node.kind(), node.range());
                if kind.contains("heredoc") || kind.contains("nowdoc") {
                    Some(range)
                } else {
                    kind.contains("string").then(|| range.start + 1..range.end)
                }
            })
            .collect()
    } else {
        Vec::new()
    };
    let own_line_break = format!("\n{match_indent}");
    let mut out = String::new();
    let mut at = 0;
    for (var, name) in template_vars(template) {
        out.push_str(&template[at..var.start].replace('\n', &own_line_break));
        at = var.end;
        let nodes = match env.get_match(name) {
            Some(node) => vec![node.clone()],
            None => env.get_multiple_matches(name),
        };
        let (Some(first), Some(last)) = (nodes.first(), nodes.last()) else {
            continue;
        };
        let captured = first.range().start..last.range().end;
        let old_indent = line_indent(source, captured.start);
        let new_indent = format!("{match_indent}{}", line_indent(template, var.start));
        let mut offset = captured.start;
        for line in source[captured].split_inclusive('\n') {
            let is_text = texts.iter().any(|text| text.contains(&offset));
            if offset == first.range().start
                || is_text
                || line.trim().is_empty()
                || old_indent == new_indent
            {
                out.push_str(line);
            } else {
                let shared = line
                    .bytes()
                    .zip(old_indent.bytes())
                    .take_while(|(a, b)| a == b)
                    .count();
                out.push_str(&new_indent);
                out.push_str(&line[shared..]);
            }
            offset += line.len();
        }
    }
    out.push_str(&template[at..].replace('\n', &own_line_break));
    out
}
