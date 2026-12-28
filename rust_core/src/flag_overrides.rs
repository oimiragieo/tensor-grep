//! ripgrep's last-flag-wins rules for the two raw-argv parsers (clap uses `overrides_with_all`).
use crate::rg_passthrough::RipgrepSearchArgs;

/// Apply one flag that overrides earlier ones. Unlisted flags are ignored.
pub fn apply_overriding_flag(args: &mut RipgrepSearchArgs, flag: &str) {
    let a = args;
    // The settings that `--ignore` / `--no-ignore` reset. `--ignore-files` is not one of them.
    let mut narrow = [
        ("dot", &mut a.ignore_dot, &mut a.no_ignore_dot),
        ("exclude", &mut a.ignore_exclude, &mut a.no_ignore_exclude),
        ("global", &mut a.ignore_global, &mut a.no_ignore_global),
        ("parent", &mut a.ignore_parent, &mut a.no_ignore_parent),
        ("vcs", &mut a.ignore_vcs, &mut a.no_ignore_vcs),
    ];
    match flag {
        "-i" | "--ignore-case" => (a.ignore_case, a.smart_case) = (true, false),
        "-S" | "--smart-case" => (a.ignore_case, a.smart_case) = (false, true),
        // One output mode in rg: the last of these replaces the others.
        "-c"
        | "--count"
        | "--count-matches"
        | "-l"
        | "--files-with-matches"
        | "--files-without-match" => {
            a.count = matches!(flag, "-c" | "--count");
            a.count_matches = flag == "--count-matches";
            a.files_with_matches = matches!(flag, "-l" | "--files-with-matches");
            a.files_without_match = flag == "--files-without-match";
        }
        "--json" => (a.json, a.no_json) = (true, false),
        "--no-json" => (a.json, a.no_json) = (false, true),
        // One mode in rg. `--no-text` and `--no-binary` both mean the default, so both are kept.
        "-a" | "--text" => (a.text, a.no_text, a.no_binary) = (true, false, false),
        "--no-text" => (a.text, a.no_text) = (false, true),
        "--no-binary" => (a.text, a.no_binary) = (false, true),
        "--ignore-files" => (a.ignore_files, a.no_ignore_files) = (true, false),
        "--no-ignore-files" => (a.ignore_files, a.no_ignore_files) = (false, true),
        "--ignore" | "--no-ignore" => {
            a.no_ignore = flag == "--no-ignore";
            a.ignore = !a.no_ignore;
            // `--ignore` agrees with an earlier `--ignore-X`, so that one is kept.
            for (_, on, off) in narrow {
                (*on, *off) = (*on && !a.no_ignore, false);
            }
        }
        _ => {
            if let Some(name) = flag.strip_prefix("--no-ignore-") {
                for (_, on, off) in narrow.into_iter().filter(|n| n.0 == name) {
                    (*on, *off) = (false, true);
                }
            } else if let Some(name) = flag.strip_prefix("--ignore-") {
                let Some(found) = narrow.iter().position(|n| n.0 == name) else {
                    return;
                };
                // Re-enabling one source after `--no-ignore` leaves the other four disabled.
                if a.no_ignore {
                    a.no_ignore = false;
                    for (_, _, off) in narrow.iter_mut() {
                        **off = true;
                    }
                }
                *narrow[found].1 = true;
                *narrow[found].2 = false;
            }
        }
    }
}
