//! Find a program on `PATH` that the repository being worked on cannot have supplied.

use std::env;
use std::path::{Path, PathBuf};

/// The first of `names` in the scripts folder of the activated environment (`VIRTUAL_ENV`).
/// Activating an environment means trusting its programs, wherever it lies.
pub fn activated_program<S: AsRef<Path>>(names: &[S]) -> Option<PathBuf> {
    let venv = PathBuf::from(env::var_os("VIRTUAL_ENV")?);
    let scripts = venv
        .is_absolute()
        .then(|| venv.join(if cfg!(windows) { "Scripts" } else { "bin" }))?;
    names
        .iter()
        .map(|name| scripts.join(name))
        .find(|path| is_executable(path))
}

/// The first of `names` in an absolute `PATH` entry that the repository cannot have supplied,
/// as a full path. `Err` says why a program was passed over, if one was. Refused: anything
/// inside a target (default: the current directory) or its working tree, inside the current
/// directory's working tree when that holds a target, or in the current directory itself.
/// Keep in step with `apply_policy.py::resolve_git`.
pub fn resolve_program(names: &[&str], targets: &[&Path]) -> Result<PathBuf, Option<String>> {
    let cwd = env::current_dir().ok();
    let os_root = os_root();
    let targets: Vec<PathBuf> = if targets.is_empty() {
        cwd.iter().flat_map(|c| spellings(c)).collect()
    } else {
        targets.iter().flat_map(|t| spellings(t)).collect()
    };
    let untrusted = untrusted_directories(&targets, &os_root);
    let here = cwd.as_deref().and_then(canonical).map(key);

    let mut ignored = None;
    for entry in env::split_paths(&env::var_os("PATH").unwrap_or_default()) {
        // A relative or empty entry is never used; it is looked at only to report it.
        let relative = !entry.is_absolute();
        for name in names {
            let Ok(candidate) = std::path::absolute(entry.join(name)) else {
                continue;
            };
            if !is_executable(&candidate) {
                continue;
            }
            let parent = candidate.parent().and_then(canonical);
            // A share or device path is refused even when no directory is distrusted.
            let mut reason = if cfg!(windows) {
                unconfinable(&candidate).or_else(|| leaves_local_drive_for_share(&candidate))
            } else {
                None
            };
            if reason.is_none() && is_inside(&untrusted, &candidate, &os_root) {
                reason = Some("inside the repository");
            }
            if let Some(reason) = reason {
                let program = name.strip_suffix(".exe").unwrap_or(name);
                ignored.get_or_insert_with(|| {
                    format!("ignored {program} at {}: {reason}", candidate.display())
                });
            } else if !relative && parent.map(key) != here {
                return Ok(candidate);
            }
        }
    }
    Err(ignored)
}

/// The directories that may not supply a program to run against `targets`.
fn untrusted_directories(targets: &[PathBuf], os_root: &str) -> Vec<PathBuf> {
    let cwd = env::current_dir().ok();
    let home = env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" })
        .map(PathBuf::from)
        .filter(|home| home.is_absolute())
        .and_then(|home| canonical(&home))
        .map(key);
    let mut untrusted = Vec::new();
    for mut directory in targets.iter().cloned() {
        if directory.is_file() {
            directory.pop();
        }
        if let Some(tree) = worktree_root(&directory) {
            untrusted.extend(spellings(tree));
        }
        untrusted.push(directory);
    }
    for spelling in cwd.iter().flat_map(|c| spellings(c)) {
        // An unrelated repository the caller happens to stand in is not distrusted.
        if let Some(tree) = worktree_root(&spelling) {
            if targets.iter().any(|t| contains(tree, t, os_root)) {
                untrusted.extend(spellings(tree));
            }
        }
    }
    // The home folder holds the user's own tools. Only that very tree is exempt: a repository
    // that merely contains it stays distrusted.
    untrusted.retain(|directory| home.is_none() || canonical(directory).map(key) != home);
    untrusted
}

/// Whether `candidate` is beneath an untrusted directory, as written or with its folder's links
/// followed. A folder that cannot be resolved cannot be shown to be outside.
fn is_inside(untrusted: &[PathBuf], candidate: &Path, os_root: &str) -> bool {
    let parent = candidate.parent().and_then(canonical);
    let name = candidate.file_name().unwrap_or_default();
    untrusted.iter().any(|root| {
        contains(root, candidate, os_root)
            || parent
                .as_ref()
                .is_none_or(|p| contains(root, &p.join(name), os_root))
    })
}

/// `path` made absolute from the current folder, without `..`. Windows has resolved that already;
/// elsewhere it is resolved on disk, as the system would.
fn from_current_folder(path: &Path) -> std::io::Result<PathBuf> {
    let full = std::path::absolute(path)?;
    let parts: Vec<_> = full.components().collect();
    let parent = std::path::Component::ParentDir;
    let Some(last) = parts.iter().rposition(|part| *part == parent) else {
        return Ok(full);
    };
    let head: PathBuf = parts[..=last].iter().collect();
    let tail: PathBuf = parts[last + 1..].iter().collect();
    Ok(head.canonicalize()?.join(tail))
}

/// The program of a `--lint-cmd` or `--test-cmd` the user typed. A path runs as typed, a relative
/// one read from the current folder. A bare name comes from the activated environment
/// (`VIRTUAL_ENV`), or else from a `PATH` entry outside the current folder and the target.
/// Commands from policy files or MCP never reach native `tg`.
pub fn resolve_validation_program(program: &str, working_dir: &Path) -> Result<PathBuf, String> {
    let typed = Path::new(program);
    if typed.parent() != Some(Path::new("")) {
        if typed.is_absolute() {
            return Ok(typed.into());
        }
        // A path the user typed names its program: it is read once, from the current folder.
        return from_current_folder(typed).map_err(|error| format!("{program}: {error}"));
    }
    let mut names = vec![program.to_string()];
    if cfg!(windows) {
        let with_exe = format!("{program}.exe");
        if program.contains('.') {
            names.push(with_exe);
        } else {
            names = vec![with_exe];
        }
    }
    let cwd = env::current_dir().ok();
    let mut targets = vec![working_dir];
    targets.extend(cwd.as_deref());
    if let Some(found) = activated_program(&names) {
        return Ok(found);
    }
    let names: Vec<&str> = names.iter().map(String::as_str).collect();
    resolve_program(&names, &targets).map_err(|notice| {
        notice.unwrap_or_else(|| format!("validation command `{program}` was not found on PATH"))
    })
}

/// Split a validation command TEMPLATE into argv tokens, honoring "double" and 'single' quotes.
/// A validation command is spawned directly (never through `sh -c` / `cmd /C`), so shell
/// metacharacters in a token are literal data, not operators — there is nothing to escape or reject.
pub fn split_validation_command_argv(command: &str) -> Vec<String> {
    let mut argv = Vec::new();
    let mut current = String::new();
    let mut started = false; // distinguishes an empty quoted token "" from "no token here"
    let mut in_quotes = false;
    let mut quote_char = '\0';

    for character in command.chars() {
        if matches!(character, '"' | '\'') {
            if in_quotes && character == quote_char {
                in_quotes = false;
                quote_char = '\0';
                continue;
            }
            if !in_quotes {
                in_quotes = true;
                quote_char = character;
                started = true;
                continue;
            }
        }
        if character.is_whitespace() && !in_quotes {
            if started || !current.is_empty() {
                argv.push(std::mem::take(&mut current));
                started = false;
            }
            continue;
        }
        started = true;
        current.push(character);
    }
    if in_quotes {
        // Unterminated quote: refuse to guess token boundaries. Returning an empty argv routes to
        // the clear "empty or unbalanced quotes" error in run_validation_command rather than
        // spawning a mis-split program.
        return Vec::new();
    }
    if started || !current.is_empty() {
        argv.push(current);
    }
    argv
}

/// Whether a template lets the edited file name be read as code or as an option, as Python's
/// policy commands decide it. Any name is taken only by a placeholder that is a complete argument
/// with, before it, no option, no `eval` and no program that runs its arguments.
fn needs_plain_name(template: &[String]) -> bool {
    let reading_module = reading_module(template).is_some();
    let mut plain_only = false;
    for (index, argument) in template.iter().enumerate() {
        let alone = argument == "$file" || argument == "{file}";
        if (argument.contains("$file") || argument.contains("{file}"))
            && (plain_only || index == 0 || !alone)
        {
            return true;
        }
        let option = argument.starts_with('-') || (cfg!(windows) && argument.starts_with('/'));
        plain_only |= (option && !(reading_module && index == 1))
            || argument == "eval"
            || runs_its_arguments(argument);
    }
    false
}

/// Modules that read a file named after them; `python -m` is no option in front of these.
const READING_MODULES: &[&str] = &[
    "py_compile",
    "compileall",
    "mypy",
    "ruff",
    "pytest",
    "flake8",
    "pylint",
    "black",
    "isort",
    "pyright",
    "bandit",
];

/// The module of a `python -m MODULE` template that only reads the files named after it.
fn reading_module(template: &[String]) -> Option<&str> {
    match template {
        [python, flag, module, ..] if flag == "-m" && is_python(python) => {
            Some(module.as_str()).filter(|module| READING_MODULES.contains(module))
        }
        _ => None,
    }
}

/// Whether `-m` with a checking module other than `pytest` stands anywhere in the template,
/// other options of Python before it or not.
fn runs_a_checking_module(template: &[String]) -> bool {
    template.iter().enumerate().any(|(index, argument)| {
        let flags = argument.strip_prefix('-').filter(|f| !f.starts_with('-'));
        let Some((_, attached)) = flags.and_then(|flags| flags.split_once('m')) else {
            return false;
        };
        let module = match attached {
            "" => template.get(index + 1).map(String::as_str),
            attached => Some(attached),
        };
        module.is_some_and(|module| module != "pytest" && READING_MODULES.contains(&module))
    })
}

fn base_name(argument: &str) -> String {
    argument
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or_default()
        .to_lowercase()
}

fn is_python(program: &str) -> bool {
    regex::Regex::new(r"^(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?$")
        .is_ok_and(|python| python.is_match(&base_name(program)))
}

/// These run their arguments as commands or code; PowerShell and make go by prefix and suffix.
fn runs_its_arguments(argument: &str) -> bool {
    let name = base_name(argument);
    let name = [".exe", ".com", ".cmd", ".bat"]
        .iter()
        .find_map(|suffix| name.strip_suffix(suffix))
        .unwrap_or(&name);
    ["cmd", "ssh", "wsl", "parallel", "watch", "just"].contains(&name)
        || name.starts_with("pwsh")
        || name.starts_with("powershell")
        || name.ends_with("make")
}

/// Checking and formatting tools that only read the files named to them. `apply_policy.py` holds
/// the same lists.
const CHECKING_TOOLS: &[&str] = &[
    "eslint",
    "prettier",
    "stylelint",
    "biome",
    "tsc",
    "ruff",
    "black",
    "isort",
    "flake8",
    "pylint",
    "mypy",
    "pyright",
    "bandit",
    "rustfmt",
    "gofmt",
    "golangci-lint",
    "clang-format",
    "clang-tidy",
    "shellcheck",
    "rubocop",
];

/// What may stand between such a tool and the name: subcommands, and flags that take no value.
const BEFORE_THE_NAME: &[&str] = &[
    "check",
    "format",
    "run",
    "lint",
    "ci",
    "--",
    "--check",
    "--fix",
    "--strict",
    "--diff",
    "--write",
    "--quiet",
    "--verbose",
    "--no-cache",
];

/// Whether a known checking tool gets the name as an argument of its own: the program, or
/// `python -m` with a checking module, then only `BEFORE_THE_NAME` up to each placeholder.
fn takes_it_as_an_argument(template: &[String]) -> bool {
    let Some((program, mut arguments)) = template.split_first() else {
        return false;
    };
    if is_python(program) {
        let Some(at) = arguments.iter().position(|argument| argument == "-m") else {
            return false;
        };
        let flags = ["-B", "-u", "-I", "-E", "-3"];
        let module = arguments.get(at + 1).map(String::as_str);
        if !arguments[..at].iter().all(|a| flags.contains(&a.as_str()))
            || !module.is_some_and(|module| READING_MODULES.contains(&module))
        {
            return false;
        }
        arguments = &arguments[at + 2..];
    } else {
        let name = base_name(program);
        let name = name.strip_suffix(".exe").or(name.strip_suffix(".cmd"));
        if !CHECKING_TOOLS.contains(&name.unwrap_or(&base_name(program))) {
            return false;
        }
    }
    let alone = |argument: &String| argument == "$file" || argument == "{file}";
    arguments.iter().enumerate().all(|(index, argument)| {
        !(argument.contains("$file") || argument.contains("{file}"))
            || (alone(argument)
                && arguments[..index]
                    .iter()
                    .all(|before| alone(before) || BEFORE_THE_NAME.contains(&before.as_str())))
    })
}

/// A file name made of these means the same inside code as outside it. ASCII on Windows, where a
/// program may read its arguments in the ANSI code page.
fn is_plain_name(name: &str) -> bool {
    let plain = if cfg!(windows) {
        r"^(?-u:[\w./\\:-])+$"
    } else {
        r"^[\p{L}\p{N}_./-]+$"
    };
    regex::Regex::new(plain).is_ok_and(|plain| plain.is_match(name))
}

/// Whether a code page reads some non-ASCII character of `text`, taken by itself, as an ASCII
/// mark or space that `counts` accepts. The system's ANSI code page and 1252 are both asked.
#[cfg(windows)]
fn turns_into(text: &str, counts: impl Fn(char, u8) -> bool) -> bool {
    use windows_sys::Win32::Globalization::{WideCharToMultiByte, CP_ACP};
    text.chars().filter(|c| !c.is_ascii()).any(|character| {
        let mut units = [0u16; 2];
        let wide = character.encode_utf16(&mut units);
        [CP_ACP, 1252].iter().any(|&page| {
            let mut bytes = [0u8; 8];
            // SAFETY: each buffer is valid for the length passed with it.
            let length = unsafe {
                WideCharToMultiByte(
                    page,
                    0,
                    wide.as_ptr(),
                    wide.len() as i32,
                    bytes.as_mut_ptr(),
                    bytes.len() as i32,
                    std::ptr::null(),
                    std::ptr::null_mut(),
                )
            };
            let byte = bytes[0];
            // A failed conversion cannot show the character to be harmless.
            length == 0
                || (length == 1
                    && byte.is_ascii()
                    && !byte.is_ascii_alphanumeric()
                    && byte != b'?'
                    && counts(character, byte))
        })
    })
}

#[cfg(not(windows))]
fn turns_into(_text: &str, _counts: impl Fn(char, u8) -> bool) -> bool {
    false
}

/// What can end an argument or be read as syntax. The wide space (U+3000) only becomes a space,
/// and an argument that holds it is always quoted.
fn breaks_out(character: char, byte: u8) -> bool {
    br#""\$`%&|<>^"#.contains(&byte)
        || byte.is_ascii_control()
        || (byte == b' ' && character != '\u{3000}')
}

/// The outermost of the repository root, the working folder and the current folder that holds
/// `file`. Every folder name below it belongs to what is being worked on; a `.git` does not show
/// that the folders above it are the user's own, so it only adds to what is judged. Empty when
/// none holds the file.
fn outermost_folder(file: &Path, working_dir: &Path) -> PathBuf {
    let repository = file
        .ancestors()
        .filter(|folder| folder.join(".git").exists() || folder.join(".jj").exists())
        .last();
    [
        repository.map(Path::to_path_buf),
        std::path::absolute(working_dir).ok(),
        env::current_dir().ok(),
    ]
    .into_iter()
    .flatten()
    .filter(|folder| file.starts_with(folder))
    .min_by_key(|folder| folder.components().count())
    .unwrap_or_default()
}

/// Characters a shell or an interpreter reads as its own.
const CODE_CHARACTERS: &[char] = &[
    '$', '`', '"', '\'', ';', '&', '|', '<', '>', '(', ')', '\r', '\n',
];

/// Whether a space in the name would split it: the placeholder stands outside quotes, as a shell
/// counts them, in an argument of several words such as `sh -c "eslint $file"`.
fn stands_bare_in_code(argument: &str) -> bool {
    if !argument.contains(char::is_whitespace) {
        return false;
    }
    let at_placeholder = |text: &str| text.starts_with("$file") || text.starts_with("{file}");
    let mut quote = None;
    let mut outer = Vec::new(); // what closes each open substitution, and the quote around it
    let mut rest = argument;
    while let Some(c) = rest.chars().next() {
        let mut next = &rest[c.len_utf8()..];
        match (c, quote) {
            _ if at_placeholder(rest) => {
                if quote.is_none() {
                    return true;
                }
            }
            (_, Some('\'')) => {
                if c == '\'' {
                    quote = None;
                }
            }
            ('\\', _) if !at_placeholder(next) => {
                next = next.strip_prefix(|_: char| true).unwrap_or_default();
            }
            ('"', Some(_)) => quote = None,
            ('"' | '\'', None) => quote = Some(c),
            (')' | '`', None) if outer.last().is_some_and(|(closes, _)| *closes == c) => {
                quote = outer.pop().and_then(|(_, around)| around);
            }
            ('`', _) => outer.push(('`', quote.take())),
            ('(', None) => outer.push((')', None)),
            ('$', _) if next.starts_with('(') => {
                outer.push((')', quote.take()));
                next = &next[1..];
            }
            _ => {}
        }
        rest = next;
    }
    false
}

/// Why the edited file `inserted` must not go into the command split as `template`, or `None`.
/// The name is judged below the outermost folder above. Above it, a program that only takes the
/// name gets the user's own folders as they are, short of what would be read as syntax. The
/// command receives the whole path, which therefore never starts like an option.
pub fn inserted_name_refusal(
    template: &[String],
    program: &Path,
    inserted: &str,
    working_dir: &Path,
) -> Option<String> {
    let file = Path::new(inserted);
    let folder = outermost_folder(file, working_dir);
    if let Some(reason) = batch_argument_refusal(program, inserted, &folder) {
        return Some(reason);
    }
    let below = file.strip_prefix(&folder).ok().and_then(Path::to_str);
    let below = below.unwrap_or(inserted);
    let above = inserted.strip_suffix(below).unwrap_or_default();
    let takes_it = takes_it_as_an_argument(template);
    let (cmd_exe, batch) = runs_through_cmd(program);
    let misread = if takes_it && !cmd_exe && !batch {
        turns_into(below, |_, _| true) || turns_into(above, breaks_out)
    } else {
        turns_into(inserted, |_, _| true)
    };
    if misread {
        return Some(format!(
            "a Windows ANSI code page reads a character of the file name '{inserted}' as \
             punctuation or a space; rename it"
        ));
    }
    let refused = if takes_it {
        ["$(", "${", "`"].iter().any(|mark| inserted.contains(mark))
    } else {
        inserted.contains(CODE_CHARACTERS)
            || (inserted.contains(char::is_whitespace)
                && template
                    .iter()
                    .any(|argument| stands_bare_in_code(argument)))
    };
    let name = if refused { inserted } else { below };
    (needs_plain_name(template) && (refused || !is_plain_name(name))).then(|| {
        format!(
            "the file name '{name}' is not plain. Put $file directly after the program, as in \
             eslint $file --fix, or rename the folder or file; not for interpreters such as python, node, sh, perl, php or \
             ruby, which would run the file. python -m mypy $file and a few other checking \
             modules are accepted. After eval, PowerShell, cmd, ssh, wsl, make, just, parallel \
             or watch only plain names are accepted"
        )
    })
}

/// Give `command` its arguments and environment. On Windows an inserted name that is not plain
/// always stands in double quotes: some programs expand or unquote a bare argument even when it
/// has no space.
pub fn prepare_validation_command(
    command: &mut std::process::Command,
    template: &[String],
    args: &[String],
    inserted: Option<&str>,
) {
    // A wrapper the command starts must not take its helpers from the working folder.
    command.env("NoDefaultCurrentDirectoryInExePath", "1");
    // Nor Python its modules; `pytest` needs the project on its path.
    if runs_a_checking_module(template) {
        command.env("PYTHONSAFEPATH", "1");
    }
    let (_, batch) = runs_through_cmd(Path::new(command.get_program()));
    for argument in args {
        // `%` in a batch file's argument is left to the standard library, which knows how it
        // is read there.
        #[cfg(windows)]
        if inserted == Some(argument)
            && !is_plain_name(argument)
            && !(batch && argument.contains('%'))
        {
            use std::os::windows::process::CommandExt;
            // Backslashes before the closing quote are doubled; a name cannot hold a quote.
            let trailing = argument.len() - argument.trim_end_matches('\\').len();
            command.raw_arg(format!("\"{argument}{}\"", "\\".repeat(trailing)));
            continue;
        }
        let _ = (inserted, batch);
        command.arg(argument);
    }
}

/// Why a path that `tg` inserts must not reach `program`, as Python's policy commands decide it:
/// on Windows a batch file, or `cmd.exe`, reads its arguments again as command text. A batch file
/// gets them escaped, so there only the part below `working_dir` is held to the rule.
pub fn batch_argument_refusal(
    program: &Path,
    inserted: &str,
    working_dir: &Path,
) -> Option<String> {
    if !cfg!(windows) {
        return None;
    }
    let (cmd_exe, batch) = runs_through_cmd(program);
    if !cmd_exe && !batch {
        return None;
    }
    let root = std::path::absolute(working_dir).ok().filter(|_| !cmd_exe);
    let below = root.and_then(|root| Path::new(inserted).strip_prefix(&root).ok()?.to_str());
    let special = [
        '&', '|', '<', '>', '^', '%', '!', '"', '\r', '\n', ';', ',', '=',
    ];
    below.unwrap_or(inserted).contains(special).then(|| {
        format!(
            "{} runs through cmd.exe, which would read part of the edited file name '{inserted}' \
             as a command; rename it or use a program that is not a batch file",
            program.display()
        )
    })
}

/// Whether `program` is `cmd.exe`, and whether it is a batch file.
fn runs_through_cmd(program: &Path) -> (bool, bool) {
    // The name as given and the one it leads to: either may be what makes it a batch file.
    let names: Vec<String> = [Some(program.to_path_buf()), program.canonicalize().ok()]
        .iter()
        .flatten()
        .filter_map(|path| path.file_name())
        .map(|name| name.to_string_lossy().to_lowercase())
        .map(|name| name.trim_end_matches(['.', ' ']).to_string())
        .collect();
    let cmd_exe = names.iter().any(|name| name == "cmd" || name == "cmd.exe");
    let batch = names
        .iter()
        .any(|name| name.ends_with(".cmd") || name.ends_with(".bat"));
    (cmd_exe, batch)
}

fn is_executable(path: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(path).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
    }
    #[cfg(not(unix))]
    path.is_file()
}

/// Whether `path` is `root` or beneath it. The root of the OS filesystem holds everything on
/// PATH, so nothing beneath it counts.
fn contains(root: &Path, path: &Path, os_root: &str) -> bool {
    let (root, path) = (PathBuf::from(key(root)), PathBuf::from(key(path)));
    path == root || (root != Path::new(os_root) && path.starts_with(&root))
}

/// A resolved path on a network share. `\\?\Volume{...}`, a volume mounted in a folder, is not.
fn is_share(path: &Path) -> bool {
    let text = path.to_string_lossy().replace('/', r"\").to_lowercase();
    text.starts_with(r"\\?\unc\")
        || text.starts_with(r"\\?\globalroot\")
        || (text.starts_with(r"\\") && !text.starts_with(r"\\?\"))
}

/// A link on a local drive that leads to a share. A mapped drive, whose root is itself a share,
/// is the user's own set-up: a repository cannot create one.
fn leaves_local_drive_for_share(path: &Path) -> Option<&'static str> {
    let why = |p: &Path| p.canonicalize().ok().and_then(|r| share_reason(&r));
    // A Store alias cannot be resolved; the folder that holds it still says where it is.
    let reason = match path.canonicalize() {
        Ok(resolved) => share_reason(&resolved),
        Err(_) => why(path.parent()?),
    }?;
    let mapped = path.ancestors().last().and_then(why).is_some();
    (!mapped).then_some(reason)
}

/// Why a resolved path is off this computer: a device path is named as one.
fn share_reason(resolved: &Path) -> Option<&'static str> {
    is_share(resolved).then(|| unconfinable(resolved).unwrap_or("on a network share"))
}

/// Why a Windows path as given cannot be confined to a local directory, in Python's words.
pub(crate) fn unconfinable(path: &Path) -> Option<&'static str> {
    let given = plain(path).to_string_lossy().replace('/', r"\");
    if given.starts_with(r"\\?\") || given.starts_with(r"\\.\") {
        Some("a device path")
    } else {
        given.starts_with(r"\\").then_some("on a network share")
    }
}

/// `/`, or the drive that holds Windows, in comparison form.
#[cfg(not(windows))]
fn os_root() -> String {
    "/".to_string()
}

#[cfg(windows)]
fn os_root() -> String {
    let mut buffer = [0u16; 260];
    // SAFETY: the buffer is writable for the length passed.
    let length = unsafe {
        windows_sys::Win32::System::SystemInformation::GetSystemDirectoryW(
            buffer.as_mut_ptr(),
            buffer.len() as u32,
        )
    } as usize;
    // A failed call leaves this empty, which exempts no drive.
    let directory = String::from_utf16_lossy(&buffer[..length.min(buffer.len())]);
    directory.chars().take(3).collect::<String>().to_lowercase()
}

/// `path` without a `\\?\` prefix, such as `canonicalize` adds on Windows, where what follows is
/// an ordinary `UNC\` or drive path. Any other form keeps its prefix.
fn plain(path: &Path) -> PathBuf {
    let spelled = path.to_string_lossy().replace('/', r"\");
    let Some(rest) = spelled.strip_prefix(r"\\?\") else {
        return path.to_path_buf();
    };
    if rest
        .get(..4)
        .is_some_and(|p| p.eq_ignore_ascii_case(r"UNC\"))
    {
        PathBuf::from(format!(r"\\{}", &rest[4..]))
    } else if matches!(rest.as_bytes(), [drive, b':'] | [drive, b':', b'\\', ..] if drive.is_ascii_alphabetic())
    {
        PathBuf::from(rest)
    } else {
        PathBuf::from(spelled)
    }
}

fn canonical(path: &Path) -> Option<PathBuf> {
    path.canonicalize().ok().map(|p| plain(&p))
}

/// `path` made absolute as written, and with links followed.
fn spellings(path: &Path) -> Vec<PathBuf> {
    let written = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let mut all = vec![plain(&written)];
    // A target that does not exist yet still resolves through its nearest existing parent.
    all.extend(written.ancestors().find_map(|parent| {
        let resolved = canonical(parent)?;
        let rest = written.strip_prefix(parent).ok()?;
        Some(if rest.as_os_str().is_empty() {
            resolved
        } else {
            resolved.join(rest)
        })
    }));
    all
}

/// Comparison form: Windows and macOS filesystems ignore case by default.
fn key(path: impl AsRef<Path>) -> String {
    let text = plain(path.as_ref()).to_string_lossy().into_owned();
    if cfg!(windows) {
        text.replace('/', r"\").to_lowercase()
    } else if cfg!(target_os = "macos") {
        text.to_lowercase()
    } else {
        text
    }
}

fn worktree_root(start: &Path) -> Option<&Path> {
    start
        .ancestors()
        .find(|dir| dir.join(".git").exists() || dir.join(".jj").exists())
}

#[cfg(test)]
mod tests {
    use super::*;

    // A repository at a drive or filesystem root cannot be set up on a test machine.
    #[test]
    fn only_the_os_root_is_too_wide_to_be_a_repository() {
        let base = if cfg!(windows) { r"C:\" } else { "/" };
        let at = |rest: &str| Path::new(base).join(rest);
        let os = key(base);
        assert!(!contains(Path::new(base), &at("users/me/rg"), &os));
        assert!(contains(&at("work/repo"), &at("work/repo/bin/rg"), &os));
        assert!(!contains(&at("work/repo"), &at("work/repo2/rg"), &os));
        // A repository at the root of another drive is still a repository.
        if cfg!(windows) {
            let drive = Path::new(r"Q:\");
            assert!(contains(drive, &drive.join("bin/rg"), &os));
        }
    }

    #[test]
    fn unconfinable_paths_say_why() {
        for local in [r"C:\t\rg.exe", r"\\?\C:\t\rg.exe", "//?/c:/t/rg.exe"] {
            assert_eq!(unconfinable(Path::new(local)), None, "{local}");
        }
        for share in [
            r"\\host\share\rg.exe",
            r"\\?\UNC\host\share\rg.exe",
            r"\\?\unc\host\share\rg.exe",
            "//?/Unc/host/share/rg.exe",
        ] {
            let why = unconfinable(Path::new(share));
            assert_eq!(why, Some("on a network share"), "{share}");
        }
        for device in [
            r"\\?\GLOBALROOT\Device\Mup\host\share\rg.exe",
            r"\\.\C:\t\rg.exe",
            r"\\?\Volume{0}\rg.exe",
        ] {
            let why = unconfinable(Path::new(device));
            assert_eq!(why, Some("a device path"), "{device}");
        }
    }

    #[test]
    fn the_extended_prefix_is_stripped_only_where_the_rest_is_ordinary() {
        let share = key(r"\\host\share\repo");
        for spelling in [r"\\?\UNC\host\share\repo", r"\\?\unc\host\share\repo"] {
            assert_eq!(key(spelling), share, "{spelling}");
        }
        assert_eq!(key(r"\\?\C:\repo"), key(r"C:\repo"));
        let volume = Path::new(r"\\?\Volume{0}\repo");
        assert_eq!(plain(volume), volume);
    }

    #[test]
    fn a_resolved_device_path_is_named_as_one() {
        let why = |path: &str| share_reason(Path::new(path));
        let device = r"\\?\GLOBALROOT\Device\Mup\host\share\rg.exe";
        assert_eq!(why(device), Some("a device path"));
        let share = r"\\?\UNC\host\share\rg.exe";
        assert_eq!(why(share), Some("on a network share"));
        assert_eq!(why(r"\\?\C:\t\rg.exe"), None);
    }

    #[test]
    fn a_resolved_volume_is_local_and_a_resolved_share_is_not() {
        for local in [r"\\?\C:\t\rg.exe", r"\\?\Volume{0}\t\rg.exe", "/usr/bin/rg"] {
            assert!(!is_share(Path::new(local)), "{local}");
        }
        for share in [
            r"\\?\UNC\host\share\rg.exe",
            r"\\host\share\rg.exe",
            r"\\?\GLOBALROOT\Device\Mup\host\share\rg.exe",
        ] {
            assert!(is_share(Path::new(share)), "{share}");
        }
    }
}
