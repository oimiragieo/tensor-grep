"""Order-preserving flag resolution for `tg search`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ResolvedSearchFlags:
    invert_match: bool
    no_invert_match: bool
    hidden: bool
    no_hidden: bool
    ignore_file_case_insensitive: bool
    no_ignore_file_case_insensitive: bool
    fixed_strings: bool
    no_fixed_strings: bool
    pcre2: bool
    no_pcre2: bool
    engine: str
    auto_hybrid_regex: bool
    no_auto_hybrid_regex: bool
    multiline: bool
    no_multiline: bool
    multiline_dotall: bool
    no_multiline_dotall: bool
    crlf: bool
    no_crlf: bool
    glob_case_insensitive: bool
    no_glob_case_insensitive: bool
    ignore: bool
    no_ignore: bool
    ignore_dot: bool
    no_ignore_dot: bool
    ignore_exclude: bool
    no_ignore_exclude: bool
    ignore_files: bool
    no_ignore_files: bool
    ignore_global: bool
    no_ignore_global: bool
    ignore_parent: bool
    no_ignore_parent: bool
    ignore_vcs: bool
    no_ignore_vcs: bool
    require_git: bool
    no_require_git: bool
    ignore_case: bool
    case_sensitive: bool
    smart_case: bool
    color: str
    color_explicit: bool
    search_zip: bool
    no_search_zip: bool
    mmap: bool
    no_mmap: bool
    unicode: bool
    no_unicode: bool
    pcre2_unicode: bool
    no_pcre2_unicode: bool
    text: bool
    no_text: bool
    binary: bool
    no_binary: bool
    one_file_system: bool
    no_one_file_system: bool
    block_buffered: bool
    no_block_buffered: bool
    byte_offset: bool
    no_byte_offset: bool
    column: bool
    no_column: bool
    include_zero: bool
    no_include_zero: bool
    line_buffered: bool
    no_line_buffered: bool
    max_columns_preview: bool
    no_max_columns_preview: bool
    trim: bool
    no_trim: bool
    json_mode: bool
    no_json: bool
    ignore_messages: bool
    no_ignore_messages: bool
    messages: bool
    no_messages: bool
    stats: bool
    no_stats: bool
    encoding: str
    no_encoding: bool
    pre: str | None
    no_pre: bool
    context_separator: str
    no_context_separator: bool
    with_filename: bool
    no_filename: bool
    line_number: bool
    line_number_explicit: bool

    def case_pair(self) -> tuple[bool, bool]:
        """Return (ignore_case, smart_case) for forwarding without reading fields in search.py."""
        return (self.ignore_case, self.smart_case)


def _last_wins_pair(
    parsed_flags: list[tuple[str, str | None]],
    pos: set[str],
    neg: set[str],
    *,
    default: bool = False,
) -> tuple[bool, bool]:
    winner: bool | None = None
    for spelling, _ in parsed_flags:
        if spelling in pos:
            winner = True
        elif spelling in neg:
            winner = False
    if winner is None:
        return (default, False)
    return (winner is True, winner is False)


def _last_wins_value_or_disable(
    parsed_flags: list[tuple[str, str | None]],
    pos: set[str],
    neg: str,
    *,
    default_value: Any,
    fallback_value: Any,
) -> tuple[Any, bool]:
    active_value = default_value
    disabled = False
    for spelling, value in parsed_flags:
        if spelling in pos:
            active_value = value if value is not None else fallback_value
            disabled = False
        elif spelling == neg:
            active_value = default_value
            disabled = True
    return active_value, disabled


# rg has one output mode: the last of these flags wins.
_OUTPUT_MODES = (
    {"-c", "--count"},
    {"--count-matches"},
    {"-l", "--files-with-matches"},
    {"--files-without-match"},
)


def resolve_output_mode(raw_search_args: Sequence[str] | None, *given: bool) -> tuple[bool, ...]:
    """(count, count_matches, files_with_matches, files_without_match), last flag winning."""
    if raw_search_args is None:
        return given
    from tensor_grep.cli.bootstrap_search_guards import _flags

    modes = set().union(*_OUTPUT_MODES)
    last = next((s for s, _ in reversed(list(_flags(raw_search_args))) if s in modes), None)
    return given if last is None else tuple(last in mode for mode in _OUTPUT_MODES)


def resolve_effective_json(
    raw_search_args: Sequence[str] | None, *, json_mode: bool, no_json: bool
) -> bool:
    """Resolve `--json` vs `--no-json` with last-flag-wins when raw argv is available."""
    if raw_search_args is None:
        return json_mode and not no_json
    from tensor_grep.cli.bootstrap_search_guards import _flags

    eff_json, _ = _last_wins_pair(list(_flags(raw_search_args)), {"--json"}, {"--no-json"})
    return eff_json


def resolve_search_flags(
    *,
    raw_search_args: Sequence[str] | None,
    color_source_name: str | None,
    invert_match: bool,
    no_invert_match: bool,
    hidden: bool,
    no_hidden: bool,
    ignore_file_case_insensitive: bool,
    no_ignore_file_case_insensitive: bool,
    fixed_strings: bool,
    no_fixed_strings: bool,
    pcre2: bool,
    no_pcre2: bool,
    engine: str,
    auto_hybrid_regex: bool,
    no_auto_hybrid_regex: bool,
    multiline: bool,
    no_multiline: bool,
    multiline_dotall: bool,
    no_multiline_dotall: bool,
    crlf: bool,
    no_crlf: bool,
    glob_case_insensitive: bool,
    no_glob_case_insensitive: bool,
    ignore: bool,
    no_ignore: bool,
    ignore_dot: bool,
    no_ignore_dot: bool,
    ignore_exclude: bool,
    no_ignore_exclude: bool,
    ignore_files: bool,
    no_ignore_files: bool,
    ignore_global: bool,
    no_ignore_global: bool,
    ignore_parent: bool,
    no_ignore_parent: bool,
    ignore_vcs: bool,
    no_ignore_vcs: bool,
    require_git: bool,
    no_require_git: bool,
    ignore_case: bool,
    case_sensitive: bool,
    smart_case: bool,
    color: str,
    search_zip: bool,
    no_search_zip: bool,
    mmap: bool,
    no_mmap: bool,
    unicode: bool,
    no_unicode: bool,
    pcre2_unicode: bool,
    no_pcre2_unicode: bool,
    text: bool,
    no_text: bool,
    binary: bool,
    no_binary: bool,
    one_file_system: bool,
    no_one_file_system: bool,
    block_buffered: bool,
    no_block_buffered: bool,
    byte_offset: bool,
    no_byte_offset: bool,
    column: bool,
    no_column: bool,
    include_zero: bool,
    no_include_zero: bool,
    line_buffered: bool,
    no_line_buffered: bool,
    max_columns_preview: bool,
    no_max_columns_preview: bool,
    trim: bool,
    no_trim: bool,
    json_mode: bool,
    no_json: bool,
    ignore_messages: bool,
    no_ignore_messages: bool,
    messages: bool,
    no_messages: bool,
    stats: bool,
    no_stats: bool,
    encoding: str,
    no_encoding: bool,
    pre: str | None,
    no_pre: bool,
    context_separator: str,
    no_context_separator: bool,
    with_filename: bool,
    no_filename: bool,
    line_number: bool,
    line_number_explicit: bool,
) -> ResolvedSearchFlags:
    if raw_search_args is None:
        eff_invert = invert_match and not no_invert_match
        eff_hidden = hidden and not no_hidden
        eff_ignore_file_ci = ignore_file_case_insensitive and not no_ignore_file_case_insensitive
        eff_fixed = fixed_strings and not no_fixed_strings
        eff_pcre2 = pcre2 and not no_pcre2 and not no_auto_hybrid_regex
        eff_no_pcre2 = no_pcre2 and not eff_pcre2
        eff_engine = (
            "default"
            if (no_pcre2 or no_auto_hybrid_regex) and str(engine or "").lower() == "pcre2"
            else engine
        )
        return ResolvedSearchFlags(
            invert_match=eff_invert,
            no_invert_match=no_invert_match and not eff_invert,
            hidden=eff_hidden,
            no_hidden=no_hidden and not eff_hidden,
            ignore_file_case_insensitive=eff_ignore_file_ci,
            no_ignore_file_case_insensitive=no_ignore_file_case_insensitive
            and not eff_ignore_file_ci,
            fixed_strings=eff_fixed,
            no_fixed_strings=no_fixed_strings and not eff_fixed,
            pcre2=eff_pcre2,
            no_pcre2=eff_no_pcre2,
            engine=eff_engine,
            auto_hybrid_regex=auto_hybrid_regex and not no_auto_hybrid_regex,
            no_auto_hybrid_regex=no_auto_hybrid_regex,
            multiline=multiline and not no_multiline,
            no_multiline=no_multiline,
            multiline_dotall=multiline_dotall and not no_multiline_dotall,
            no_multiline_dotall=no_multiline_dotall,
            crlf=crlf and not no_crlf,
            no_crlf=no_crlf,
            glob_case_insensitive=glob_case_insensitive and not no_glob_case_insensitive,
            no_glob_case_insensitive=no_glob_case_insensitive,
            ignore=ignore and not no_ignore,
            no_ignore=no_ignore,
            ignore_dot=ignore_dot and not no_ignore_dot,
            no_ignore_dot=no_ignore_dot,
            ignore_exclude=ignore_exclude and not no_ignore_exclude,
            no_ignore_exclude=no_ignore_exclude,
            ignore_files=ignore_files and not no_ignore_files,
            no_ignore_files=no_ignore_files,
            ignore_global=ignore_global and not no_ignore_global,
            no_ignore_global=no_ignore_global,
            ignore_parent=ignore_parent and not no_ignore_parent,
            no_ignore_parent=no_ignore_parent,
            ignore_vcs=ignore_vcs and not no_ignore_vcs,
            no_ignore_vcs=no_ignore_vcs,
            require_git=require_git and not no_require_git,
            no_require_git=no_require_git,
            ignore_case=ignore_case and not case_sensitive and not smart_case,
            case_sensitive=case_sensitive and not smart_case,
            smart_case=smart_case,
            color=color,
            color_explicit=(color_source_name is not None and color_source_name != "DEFAULT")
            or color != "auto",
            search_zip=search_zip and not no_search_zip,
            no_search_zip=no_search_zip,
            mmap=mmap and not no_mmap,
            no_mmap=no_mmap,
            unicode=unicode and not no_unicode,
            no_unicode=no_unicode,
            pcre2_unicode=pcre2_unicode and not no_pcre2_unicode,
            no_pcre2_unicode=no_pcre2_unicode,
            text=text and not no_text,
            no_text=no_text,
            binary=binary and not no_binary,
            no_binary=no_binary,
            one_file_system=one_file_system and not no_one_file_system,
            no_one_file_system=no_one_file_system,
            block_buffered=block_buffered and not no_block_buffered,
            no_block_buffered=no_block_buffered,
            byte_offset=byte_offset and not no_byte_offset,
            no_byte_offset=no_byte_offset,
            column=column and not no_column,
            no_column=no_column,
            include_zero=include_zero and not no_include_zero,
            no_include_zero=no_include_zero,
            line_buffered=line_buffered and not no_line_buffered,
            no_line_buffered=no_line_buffered,
            max_columns_preview=max_columns_preview and not no_max_columns_preview,
            no_max_columns_preview=no_max_columns_preview,
            trim=trim and not no_trim,
            no_trim=no_trim,
            json_mode=json_mode and not no_json,
            no_json=no_json,
            ignore_messages=ignore_messages and not no_ignore_messages,
            no_ignore_messages=no_ignore_messages,
            messages=messages and not no_messages,
            no_messages=no_messages,
            stats=stats and not no_stats,
            no_stats=no_stats,
            encoding="auto" if no_encoding else encoding,
            no_encoding=no_encoding,
            pre=None if no_pre else pre,
            no_pre=no_pre,
            context_separator="--" if no_context_separator else context_separator,
            no_context_separator=no_context_separator,
            with_filename=with_filename and not no_filename,
            no_filename=no_filename,
            line_number=line_number,
            line_number_explicit=line_number_explicit,
        )

    from tensor_grep.cli.bootstrap_search_guards import parse_search_flags, resolve_ignore_pairs

    parsed_flags = parse_search_flags(raw_search_args)

    eff_color = color
    color_explicit = False
    for spelling, value in parsed_flags:
        if spelling == "--color":
            color_explicit = True
            if value is not None:
                eff_color = value
        elif spelling in {"-p", "--pretty"}:
            eff_color = "auto"
            color_explicit = False

    eff_engine = "default"
    eff_pcre2 = False
    eff_no_pcre2 = False
    eff_auto_hybrid = False
    eff_no_auto_hybrid = False
    for spelling, value in parsed_flags:
        if spelling in {"-P", "--pcre2"}:
            eff_engine = "pcre2"
            eff_pcre2 = True
            eff_no_pcre2 = False
            eff_auto_hybrid = False
            eff_no_auto_hybrid = False
        elif spelling == "--no-pcre2":
            eff_engine = "default"
            eff_pcre2 = False
            eff_no_pcre2 = True
            eff_auto_hybrid = False
        elif spelling == "--auto-hybrid-regex":
            eff_engine = "auto"
            eff_pcre2 = False
            eff_no_pcre2 = False
            eff_auto_hybrid = True
            eff_no_auto_hybrid = False
        elif spelling == "--no-auto-hybrid-regex":
            eff_engine = "default"
            eff_pcre2 = False
            eff_auto_hybrid = False
            eff_no_auto_hybrid = True
        elif spelling == "--engine" and value is not None:
            eff_engine = value
            eff_pcre2 = False
            eff_no_pcre2 = False
            eff_auto_hybrid = False
            eff_no_auto_hybrid = False

    last_case_mode: str | None = None
    for spelling, _ in parsed_flags:
        if spelling in {"-i", "--ignore-case"}:
            last_case_mode = "ignore"
        elif spelling in {"-s", "--case-sensitive"}:
            last_case_mode = "sensitive"
        elif spelling in {"-S", "--smart-case"}:
            last_case_mode = "smart"

    # -p implies --line-number, so it takes part in the last-flag-wins scan (as in rg).
    ln_pos, ln_neg = _last_wins_pair(
        parsed_flags, {"-n", "--line-number", "-p", "--pretty"}, {"-N", "--no-line-number"}
    )
    if ln_pos:
        eff_line_number = True
        eff_line_number_explicit = True
    elif ln_neg:
        eff_line_number = False
        eff_line_number_explicit = True
    else:
        eff_line_number = line_number
        eff_line_number_explicit = line_number_explicit

    eff_encoding, eff_no_encoding = _last_wins_value_or_disable(
        parsed_flags,
        {"-E", "--encoding"},
        "--no-encoding",
        default_value="auto",
        fallback_value=encoding,
    )
    eff_pre, eff_no_pre = _last_wins_value_or_disable(
        parsed_flags,
        {"--pre"},
        "--no-pre",
        default_value=None,
        fallback_value=pre,
    )
    eff_ctx_sep, eff_no_ctx_sep = _last_wins_value_or_disable(
        parsed_flags,
        {"--context-separator"},
        "--no-context-separator",
        default_value="--",
        fallback_value=context_separator,
    )

    eff_invert, eff_no_invert = _last_wins_pair(
        parsed_flags, {"-v", "--invert-match"}, {"--no-invert-match"}
    )
    eff_hidden, eff_no_hidden = _last_wins_pair(parsed_flags, {"-.", "--hidden"}, {"--no-hidden"})
    eff_ignore_file_ci, eff_no_ignore_file_ci = _last_wins_pair(
        parsed_flags, {"--ignore-file-case-insensitive"}, {"--no-ignore-file-case-insensitive"}
    )
    eff_fixed, eff_no_fixed = _last_wins_pair(
        parsed_flags, {"-F", "--fixed-strings"}, {"--no-fixed-strings"}
    )
    eff_multiline, eff_no_multiline = _last_wins_pair(
        parsed_flags, {"-U", "--multiline"}, {"--no-multiline"}
    )
    eff_multiline_dotall, eff_no_multiline_dotall = _last_wins_pair(
        parsed_flags, {"--multiline-dotall"}, {"--no-multiline-dotall"}
    )
    eff_crlf, eff_no_crlf = _last_wins_pair(parsed_flags, {"--crlf"}, {"--no-crlf"})
    eff_glob_ci, eff_no_glob_ci = _last_wins_pair(
        parsed_flags, {"--glob-case-insensitive"}, {"--no-glob-case-insensitive"}
    )
    ignore_pairs = resolve_ignore_pairs(parsed_flags)
    eff_ignore, eff_no_ignore = ignore_pairs[""]
    eff_ignore_dot, eff_no_ignore_dot = ignore_pairs["dot"]
    eff_ignore_exclude, eff_no_ignore_exclude = ignore_pairs["exclude"]
    eff_ignore_files, eff_no_ignore_files = ignore_pairs["files"]
    eff_ignore_global, eff_no_ignore_global = ignore_pairs["global"]
    eff_ignore_parent, eff_no_ignore_parent = ignore_pairs["parent"]
    eff_ignore_vcs, eff_no_ignore_vcs = ignore_pairs["vcs"]
    eff_require_git, eff_no_require_git = _last_wins_pair(
        parsed_flags, {"--require-git"}, {"--no-require-git"}
    )
    eff_search_zip, eff_no_search_zip = _last_wins_pair(
        parsed_flags, {"-z", "--search-zip"}, {"--no-search-zip"}
    )
    eff_mmap, eff_no_mmap = _last_wins_pair(parsed_flags, {"--mmap"}, {"--no-mmap"}, default=mmap)
    eff_unicode, eff_no_unicode = _last_wins_pair(parsed_flags, {"--unicode"}, {"--no-unicode"})
    eff_pcre2_unicode, eff_no_pcre2_unicode = _last_wins_pair(
        parsed_flags, {"--pcre2-unicode"}, {"--no-pcre2-unicode"}
    )
    # One mode in rg. `--no-text` and `--no-binary` both mean the default, so both are kept.
    text_flags = {"-a", "--text", "--no-text", "--binary", "--no-binary"}
    text_mode = next((s for s, _ in reversed(parsed_flags) if s in text_flags), None)
    eff_text, eff_binary = text_mode in {"-a", "--text"}, text_mode == "--binary"
    seen = set() if eff_text or eff_binary else {s for s, _ in parsed_flags}
    eff_no_text, eff_no_binary = "--no-text" in seen, "--no-binary" in seen
    eff_one_fs, eff_no_one_fs = _last_wins_pair(
        parsed_flags, {"--one-file-system"}, {"--no-one-file-system"}
    )
    eff_block_buf, eff_no_block_buf = _last_wins_pair(
        parsed_flags, {"--block-buffered"}, {"--no-block-buffered"}
    )
    eff_byte_offset, eff_no_byte_offset = _last_wins_pair(
        parsed_flags, {"-b", "--byte-offset"}, {"--no-byte-offset"}
    )
    eff_column, eff_no_column = _last_wins_pair(parsed_flags, {"--column"}, {"--no-column"})
    eff_include_zero, eff_no_include_zero = _last_wins_pair(
        parsed_flags, {"--include-zero"}, {"--no-include-zero"}
    )
    eff_line_buf, eff_no_line_buf = _last_wins_pair(
        parsed_flags, {"--line-buffered"}, {"--no-line-buffered"}
    )
    eff_max_col_prev, eff_no_max_col_prev = _last_wins_pair(
        parsed_flags, {"--max-columns-preview"}, {"--no-max-columns-preview"}
    )
    eff_trim, eff_no_trim = _last_wins_pair(parsed_flags, {"--trim"}, {"--no-trim"})
    eff_json, eff_no_json = _last_wins_pair(parsed_flags, {"--json"}, {"--no-json"})
    eff_ignore_msg, eff_no_ignore_msg = _last_wins_pair(
        parsed_flags, {"--ignore-messages"}, {"--no-ignore-messages"}
    )
    eff_messages, eff_no_messages = _last_wins_pair(parsed_flags, {"--messages"}, {"--no-messages"})
    eff_stats, eff_no_stats = _last_wins_pair(parsed_flags, {"--stats"}, {"--no-stats"})
    eff_with_filename, eff_no_filename = _last_wins_pair(
        parsed_flags, {"-H", "--with-filename"}, {"-I", "--no-filename"}
    )

    return ResolvedSearchFlags(
        invert_match=eff_invert,
        no_invert_match=eff_no_invert,
        hidden=eff_hidden,
        no_hidden=eff_no_hidden,
        ignore_file_case_insensitive=eff_ignore_file_ci,
        no_ignore_file_case_insensitive=eff_no_ignore_file_ci,
        fixed_strings=eff_fixed,
        no_fixed_strings=eff_no_fixed,
        pcre2=eff_pcre2,
        no_pcre2=eff_no_pcre2,
        engine=eff_engine,
        auto_hybrid_regex=eff_auto_hybrid,
        no_auto_hybrid_regex=eff_no_auto_hybrid,
        multiline=eff_multiline,
        no_multiline=eff_no_multiline,
        multiline_dotall=eff_multiline_dotall,
        no_multiline_dotall=eff_no_multiline_dotall,
        crlf=eff_crlf,
        no_crlf=eff_no_crlf,
        glob_case_insensitive=eff_glob_ci,
        no_glob_case_insensitive=eff_no_glob_ci,
        ignore=eff_ignore,
        no_ignore=eff_no_ignore,
        ignore_dot=eff_ignore_dot,
        no_ignore_dot=eff_no_ignore_dot,
        ignore_exclude=eff_ignore_exclude,
        no_ignore_exclude=eff_no_ignore_exclude,
        ignore_files=eff_ignore_files,
        no_ignore_files=eff_no_ignore_files,
        ignore_global=eff_ignore_global,
        no_ignore_global=eff_no_ignore_global,
        ignore_parent=eff_ignore_parent,
        no_ignore_parent=eff_no_ignore_parent,
        ignore_vcs=eff_ignore_vcs,
        no_ignore_vcs=eff_no_ignore_vcs,
        require_git=eff_require_git,
        no_require_git=eff_no_require_git,
        ignore_case=last_case_mode == "ignore",
        case_sensitive=last_case_mode == "sensitive",
        smart_case=last_case_mode == "smart",
        color=eff_color,
        color_explicit=color_explicit,
        search_zip=eff_search_zip,
        no_search_zip=eff_no_search_zip,
        mmap=eff_mmap,
        no_mmap=eff_no_mmap,
        unicode=eff_unicode,
        no_unicode=eff_no_unicode,
        pcre2_unicode=eff_pcre2_unicode,
        no_pcre2_unicode=eff_no_pcre2_unicode,
        text=eff_text,
        no_text=eff_no_text,
        binary=eff_binary,
        no_binary=eff_no_binary,
        one_file_system=eff_one_fs,
        no_one_file_system=eff_no_one_fs,
        block_buffered=eff_block_buf,
        no_block_buffered=eff_no_block_buf,
        byte_offset=eff_byte_offset,
        no_byte_offset=eff_no_byte_offset,
        column=eff_column,
        no_column=eff_no_column,
        include_zero=eff_include_zero,
        no_include_zero=eff_no_include_zero,
        line_buffered=eff_line_buf,
        no_line_buffered=eff_no_line_buf,
        max_columns_preview=eff_max_col_prev,
        no_max_columns_preview=eff_no_max_col_prev,
        trim=eff_trim,
        no_trim=eff_no_trim,
        json_mode=eff_json,
        no_json=eff_no_json,
        ignore_messages=eff_ignore_msg,
        no_ignore_messages=eff_no_ignore_msg,
        messages=eff_messages,
        no_messages=eff_no_messages,
        stats=eff_stats,
        no_stats=eff_no_stats,
        encoding=eff_encoding,
        no_encoding=eff_no_encoding,
        pre=eff_pre,
        no_pre=eff_no_pre,
        context_separator=eff_ctx_sep,
        no_context_separator=eff_no_ctx_sep,
        with_filename=eff_with_filename,
        no_filename=eff_no_filename,
        line_number=eff_line_number,
        line_number_explicit=eff_line_number_explicit,
    )
