//! Fills a rewrite template.
//!
//! ast-grep's own replacer counts indentation in spaces only and re-indents every following line,
//! so it breaks tab-indented code and changes the text of multi-line strings.
use super::*;
use ast_grep_core::tree_sitter::StrDoc;

/// The variables of a template: byte range and name, `$NAME` or `$$$NAME`. `$1` is plain text.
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
        if len == 0 || (sigils < 3 && rest.as_bytes()[sigils].is_ascii_digit()) {
            at = start + 1;
            continue;
        }
        at = start + sigils + len;
        vars.push((start..at, &template[start + sigils..at]));
    }
    vars
}

/// `$$$` without a name.
fn has_anonymous_capture(text: &str) -> bool {
    text.match_indices("$$$").any(|(at, sigils)| {
        !text[at + sigils.len()..]
            .starts_with(|c: char| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_')
    })
}

/// A variable that the pattern does not capture would silently become nothing.
pub(super) fn ensure_template_vars_captured(
    pattern_text: &str,
    pattern: &Pattern,
    template: &str,
) -> Result<()> {
    if has_anonymous_capture(pattern_text) && has_anonymous_capture(template) {
        anyhow::bail!(
            "Invalid rewrite: `$$$` without a name cannot be used in the replacement; name it in both, for example `$$$ARGS`"
        );
    }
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

/// The outermost string nodes, in order. A line that starts inside one is text, not code.
fn string_ranges(matched: &NodeMatch<'_, StrDoc<SupportLang>>) -> Vec<Range<usize>> {
    let mut ranges: Vec<Range<usize>> = Vec::new();
    for node in matched.dfs() {
        let (kind, range) = (node.kind(), node.range());
        // Between the parts of a concatenated string there is code.
        if kind.contains("string")
            && kind != "concatenated_string"
            && ranges.last().is_none_or(|last| range.start >= last.end)
        {
            ranges.push(range);
        }
    }
    ranges
}

pub(super) fn render_replacement(
    source: &str,
    matched: &NodeMatch<'_, StrDoc<SupportLang>>,
    template: &str,
) -> String {
    let env = matched.get_env();
    let range = matched.range();
    // Finding the indentation walks back to the start of the line, which can be far away.
    let match_indent = if template.contains('\n') || source[range.clone()].contains('\n') {
        line_indent(source, range.start)
    } else {
        ""
    };
    let own_line_break = format!("\n{match_indent}");
    let mut strings = None;
    let mut out = String::new();
    let mut at = 0;
    for (var, name) in template_vars(template) {
        out.push_str(&template[at..var.start].replace('\n', &own_line_break));
        at = var.end;
        // One name can stand for a single and for a multiple capture.
        let single = env.get_match(name).map(|node| vec![node.clone()]);
        let multiple = env.get_multiple_matches(name);
        let nodes = match single {
            Some(single) if multiple.is_empty() || !template[var.clone()].starts_with("$$$") => {
                single
            }
            _ => multiple,
        };
        let (Some(first), Some(last)) = (nodes.first(), nodes.last()) else {
            continue;
        };
        let captured = first.range().start..last.range().end;
        let text = &source[captured.clone()];
        if !text.contains('\n') {
            out.push_str(text);
            continue;
        }
        let old_indent = line_indent(source, captured.start);
        let new_indent = format!("{match_indent}{}", line_indent(template, var.start));
        if old_indent == new_indent {
            out.push_str(text);
            continue;
        }
        let strings = strings.get_or_insert_with(|| string_ranges(matched));
        let mut offset = captured.start;
        for line in text.split_inclusive('\n') {
            let before = strings.partition_point(|string| string.start < offset);
            let is_text = before > 0 && offset < strings[before - 1].end;
            if offset == captured.start || is_text || line.trim().is_empty() {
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
