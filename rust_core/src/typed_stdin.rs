//! A search that reads what a person types at a terminal gets no time limit and stays in tg's
//! process group: a background group is stopped (SIGTTIN) as soon as it reads the terminal.

use std::io::IsTerminal;

pub(crate) fn reads_typed_stdin(command: &str, args: &[String]) -> bool {
    command == "search" && names_stdin(args) && std::io::stdin().is_terminal()
}

/// `-f -` in any spelling, or a `-` path. Mirrors `_typed_at_terminal` in
/// `cli/subprocess_policy.py`. It can over-match (`-r -`); at a terminal such a search has no
/// time limit.
fn names_stdin(args: &[String]) -> bool {
    args.iter().any(|arg| {
        arg == "-"
            || arg == "--file=-"
            || (arg.starts_with('-')
                && !arg.starts_with("--")
                && (arg.ends_with("f-") || arg.ends_with("f=-")))
    })
}

#[cfg(test)]
mod tests {
    #[test]
    fn only_spellings_that_read_stdin_match() {
        let names = |arg: &str| super::names_stdin(&[arg.to_string()]);
        for arg in ["-", "-f-", "-f=-", "-if-", "--file=-"] {
            assert!(names(arg), "{arg}");
        }
        for arg in ["needle", "-f", "-i", "--file", "--file=p.txt", "--pdf-"] {
            assert!(!names(arg), "{arg}");
        }
    }
}
