use super::*;

#[test]
fn clean_prefix_preserves_text_when_binary_matcher_compilation_failed() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("sample.txt");
    let mut bytes = vec![b'x'; 65536];
    bytes.extend_from_slice(b"\nneedle\0payload\n");
    std::fs::write(&path, bytes).unwrap();
    let matcher = SearchMatcher::new("needle", false, true).unwrap();
    let binary_matcher: Result<RegexMatcher> = Err(anyhow::anyhow!("forced compile error"));
    let (matches, binary) = collect_matches(&path, None, false, &matcher, &binary_matcher).unwrap();
    assert_eq!(matches.len(), 1);
    assert_eq!(matches[0].line, 2);
    assert_eq!(matches[0].text, "needle\0payload");
    assert!(binary.is_none());
}

#[test]
fn prefix_nul_propagates_binary_matcher_compilation_failure() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("sample.txt");
    std::fs::write(&path, b"needle\0payload\n").unwrap();
    let matcher = SearchMatcher::new("needle", false, true).unwrap();
    let binary_matcher: Result<RegexMatcher> = Err(anyhow::anyhow!("forced compile error"));
    let error = collect_matches(&path, None, false, &matcher, &binary_matcher).unwrap_err();
    assert!(error
        .to_string()
        .contains("failed to compile binary search pattern"));
    assert!(error.to_string().contains("forced compile error"));
}

#[test]
fn ascii_byte_has_non_ascii_simple_fold_matches_regex_syntax_exhaustively() {
    use regex_syntax::hir::{ClassUnicode, ClassUnicodeRange};

    for byte in 0u8..128u8 {
        let ch = byte as char;
        let mut cls = ClassUnicode::new([ClassUnicodeRange::new(ch, ch)]);
        cls.case_fold_simple();
        let has_non_ascii_fold = cls
            .iter()
            .any(|range| !range.start().is_ascii() || !range.end().is_ascii());
        assert_eq!(
            ascii_byte_has_non_ascii_simple_fold(byte),
            has_non_ascii_fold,
            "mismatch for ASCII byte {byte:#04x} ({ch:?})"
        );
    }
}

#[test]
fn fixed_string_prefilter_trigrams_drops_unsafe_ascii_fold_trigrams_under_ignore_case() {
    assert_eq!(fixed_string_prefilter_trigrams("ab", false), None);
    assert_eq!(
        fixed_string_prefilter_trigrams("key", false),
        Some(vec![*b"key"])
    );
    assert_eq!(
        fixed_string_prefilter_trigrams("Key", false),
        Some(vec![*b"key"])
    );

    assert_eq!(fixed_string_prefilter_trigrams("ab", true), None);
    assert_eq!(fixed_string_prefilter_trigrams("café", true), None);
    assert_eq!(fixed_string_prefilter_trigrams("key", true), None);
    assert_eq!(fixed_string_prefilter_trigrams("sun", true), None);
    assert_eq!(fixed_string_prefilter_trigrams("ask", true), None);
    assert_eq!(
        fixed_string_prefilter_trigrams("alpha_key", true),
        Some(vec![*b"alp", *b"lph", *b"pha", *b"ha_"])
    );
    assert_eq!(
        fixed_string_prefilter_trigrams("needle", true),
        Some(vec![*b"nee", *b"eed", *b"edl", *b"dle"])
    );
}

#[test]
fn search_matcher_fixed_ignore_case_uses_unicode_simple_case_folding() {
    let key_ci = SearchMatcher::new("key", true, true).unwrap();
    assert!(key_ci.is_match("\u{212A}ey word".as_bytes()));
    assert!(key_ci.is_match("alpha_\u{212A}ey tag".as_bytes()));

    let key_cs = SearchMatcher::new("key", false, true).unwrap();
    assert!(!key_cs.is_match("\u{212A}ey word".as_bytes()));

    let sun_ci = SearchMatcher::new("sun", true, true).unwrap();
    assert!(sun_ci.is_match("\u{017F}un rise".as_bytes()));

    let sun_cs = SearchMatcher::new("sun", false, true).unwrap();
    assert!(!sun_cs.is_match("\u{017F}un rise".as_bytes()));

    let cafe_ci = SearchMatcher::new("café", true, true).unwrap();
    assert!(cafe_ci.is_match("Bienvenue au CAFÉ".as_bytes()));
}

#[test]
fn test_c3_f25_prefilter_disables_trigrams_for_replacement_char_literals() {
    assert_eq!(fixed_string_prefilter_trigrams("a\u{FFFD}b", false), None);
    assert_eq!(fixed_string_prefilter_trigrams("\u{FFFD}", false), None);
    assert_eq!(fixed_string_prefilter_trigrams("a\u{FFFD}b", true), None);
    assert_eq!(safe_prefilter_trigrams(b"a\xffb", false), None);

    assert!(fixed_string_prefilter_trigrams("needle", false).is_some());
    assert!(fixed_string_prefilter_trigrams("caf\u{00E9}", false).is_some());
}

#[test]
fn smart_case_regex_ignores_uppercase_class_escapes_and_preserves_fixed_literals() {
    use crate::native_search::smart_case_pattern_is_case_insensitive_for_mode;

    assert!(smart_case_pattern_is_case_insensitive_for_mode(
        r"\Sfoo", false
    ));
    assert!(smart_case_pattern_is_case_insensitive_for_mode(
        r"\pLfoo", false
    ));
    assert!(!smart_case_pattern_is_case_insensitive_for_mode(
        "Foo", false
    ));
    assert!(!smart_case_pattern_is_case_insensitive_for_mode(
        r"\S", false
    ));
    assert!(!smart_case_pattern_is_case_insensitive_for_mode(
        r"\Sfoo", true
    ));
}
