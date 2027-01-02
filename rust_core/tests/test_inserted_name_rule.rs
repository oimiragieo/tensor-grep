//! Which file names a validation command template takes.

use std::path::Path;

use tensor_grep_rs::trusted_program::{inserted_name_refusal, split_validation_command_argv};

// The rows of tests/unit/test_apply_policy_placeholders.py: both programs must answer alike.
const PLAIN_NAME: &str = "src/a_b-1.py";
const OTHER_NAME: &str = "a b (1).py";
const CODE_TEMPLATES: &[&str] = &[
    r##"sh -c "cat $file""##,
    r##"env sh -c "cat {file}""##,
    r##"bash --norc -c "cat $file""##,
    r##"bash -lc "cat $file""##,
    "sh -c $file",
    "sh -c -- {file}",
    r##"python -c "print('$file')" "##,
    "python -c$file",
    r##"node -e "f('$file')" "##,
    "node --eval=$file",
    "node -p $file",
    "perl -e $file",
    r##"ruby -e "x='$file'" "##,
    r##"pwsh -c "gc $file""##,
    "pwsh -Command Get-Content $file",
    "powershell -Comm gc $file",
    "powershell -EncodedCommand $file",
    "powershell Get-Content $file",
    "cmd /c type $file",
    r##"cmd /k type "$file""##,
    "cmd.exe /s/c type $file",
    r##"awk "BEGIN { f = $file }""##,
    "ssh host cat $file",
    "wsl cat $file",
    "ssh host pwsh -File check.ps1 $file",
    "wsl pwsh -File check.ps1 $file",
    "cmd /c pwsh -File check.ps1 $file",
    "make VAR=$file",
    "gmake check VAR=$file",
    "parallel echo $file",
    "watch cat $file",
    "lint src/{file}",
    "lint $file.bak",
    "lint -lc=$file",
    "lint -c=$file",
    "lint path={file}",
    "just VAR=$file",
    "mingw32-make VAR=$file",
    "powershell ./lint.ps1 -File $file",
    "powershell ./lint.ps1 -File lint.ini $file",
    "pwsh -File check.ps1 $file",
    "php -r=$file",
    "php --run=$file",
    "php -B $file",
    "pwsh-preview -Command $file",
    "pwsh-preview $file",
    "env pwsh $file",
    "sh -c -- $file",
    "lint --path=$file",
    r##"lint "--path=$file""##,
    "lint -o=$file",
    "lint -f=$file",
    "lint -- $file",
    "eslint --fix $file",
    "eslint --name=$file",
    "lint -c lint.ini --fix $file",
    "$file --version",
    "bash -c -o pipefail $file",
    "bash -lc -o pipefail $file",
    "deno eval $file",
    "python -W ignore -c $file",
    "ruff check --fix $file",
    r##"sh -c "cat \"$1\"" x "$file""##,
    "lint -c lint.ini $file",
    "just lint $file",
    "just.exe lint $file",
    "python -m runpy $file",
    "python -m pdb $file",
    "python -m cProfile $file",
    "python -m profile $file",
    "python -m trace $file",
    "python -m timeit $file",
    "python -m doctest $file",
    "python -m mypy --strict $file",
    "python -W error -m mypy $file",
    "python -mmypy $file",
    "py -3 -m mypy $file",
    "pythonw -m mypy $file",
    "node -m mypy $file",
    "env python -m mypy $file",
    "uv run --no-sync lint $file",
];
const DATA_TEMPLATES: &[&str] = &[
    "eslint $file",
    "eslint $file --fix",
    "ruff check $file",
    "ruff check $file --fix",
    "mypy $file",
    "sh check.sh $file",
    r##"python -m py_compile "$file""##,
    "python -m compileall $file",
    "python -m mypy $file",
    "python3 -m ruff $file",
    "python3.12 -m pytest $file",
    "python.exe -m flake8 $file",
    "py -m pylint $file",
    "python -m black $file",
    "python -m isort $file",
    "python -m pyright $file",
    "python -m bandit $file",
];

fn refused(program: &str, template: &str, name: &str) -> bool {
    let working_dir = std::env::current_dir().unwrap();
    let inserted = working_dir.join(name);
    inserted_name_refusal(
        &split_validation_command_argv(template),
        Path::new(program),
        inserted.to_str().unwrap(),
        &working_dir,
    )
    .is_some()
}

#[test]
fn a_name_inside_code_or_after_an_option_must_be_plain() {
    let windows_only: &[&str] = if cfg!(windows) {
        &["lint /fix $file"]
    } else {
        &[]
    };
    for template in CODE_TEMPLATES.iter().chain(windows_only) {
        assert!(refused("tool", template, OTHER_NAME), "{template}");
        assert!(!refused("tool", template, PLAIN_NAME), "{template}");
    }
}

#[test]
fn a_name_passed_as_data_is_not_restricted() {
    for template in DATA_TEMPLATES {
        assert!(!refused("tool", template, OTHER_NAME), "{template}");
    }
    for name in ["app/(group)/[id]/page.tsx", "$slug.tsx"] {
        for template in ["eslint $file", "eslint \"$file\"", "eslint $file --fix"] {
            assert!(!refused("tool", template, name), "{template} {name}");
            assert!(!refused("lint.cmd", template, name), "{template} {name}");
        }
    }
}

#[test]
fn a_batch_file_is_not_given_a_name_it_would_split() {
    for name in ["a;b.py", "a,b.py", "a=b.py", "a&b.py"] {
        assert_eq!(
            refused("lint.cmd", "lint {file}", name),
            cfg!(windows),
            "{name}"
        );
        assert!(!refused("lint.exe", "lint {file}", name), "{name}");
    }
    for name in ["@x.py", "@scope/x.py", "+x.py", "-x.py"] {
        assert!(!refused("lint.cmd", "lint {file}", name), "{name}");
    }
}

/// What `page` makes of `character`, when that is a single byte.
#[cfg(windows)]
fn best_fit(page: u32, character: char) -> Option<u8> {
    use windows_sys::Win32::Globalization::WideCharToMultiByte;
    let wide: Vec<u16> = character.encode_utf16(&mut [0; 2]).to_vec();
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
    (length == 1).then_some(bytes[0])
}

#[cfg(windows)]
#[test]
fn a_character_a_code_page_reads_as_punctuation_is_refused_everywhere() {
    let mut refused_count = 0;
    for character in (0x80..=0xffff).filter_map(char::from_u32) {
        // 0 is the system code page.
        let punctuation = [0, 1252].iter().any(|&page| {
            best_fit(page, character)
                .is_some_and(|b| b.is_ascii() && !b.is_ascii_alphanumeric() && b != b'?')
        });
        let name = format!("a{character}b.py");
        let code = u32::from(character);
        assert_eq!(
            refused("tool", "tool $file", &name),
            punctuation,
            "U+{code:04X}"
        );
        refused_count += usize::from(punctuation);
    }
    assert!(refused_count > 10, "{refused_count}");
}

#[test]
fn single_characters_of_the_code_page_rule() {
    // U+2007 is left out: its best fit is the non-breaking space, which is not ASCII.
    let spaces = (0x2000..=0x200a)
        .filter(|&code| code != 0x2007)
        .filter_map(char::from_u32);
    for character in spaces.chain(['\u{3000}', '\u{ff0a}', '\u{ff02}', '\u{ff3c}']) {
        let name = format!("a{character}b.py");
        assert_eq!(
            refused("tool", "tool $file", &name),
            cfg!(windows),
            "{name:?}"
        );
    }
    for name in [
        "\u{e9}.py",
        "\u{65e5}\u{672c}.py",
        "\u{100}.py",
        "\u{416}.py",
    ] {
        assert!(!refused("tool", "tool $file", name), "{name}");
    }
}

#[test]
fn the_rows_for_characters_outside_ascii() {
    // Windows: a code page reads these as punctuation or a space.
    for name in [
        "a\u{ff02}b.py",
        "a\u{2ba}b.py",
        "a\u{ff3c}b.py",
        "a\u{3000}b.py",
        "a\u{2003}b.py",
        "a\u{ff0a}b.py",
        "a\u{ff0d}b.py",
    ] {
        for template in DATA_TEMPLATES {
            assert_eq!(refused("tool", template, name), cfg!(windows), "{name:?}");
        }
    }
    for name in [
        "\u{e9}.py",
        "\u{65e5}\u{672c}.py",
        "\u{100}.py",
        "\u{416}.py",
        "a\u{2013}b.py",
        "a\u{201c}b\u{201d}.py",
        "a\u{2018}b\u{2019}.py",
    ] {
        for template in DATA_TEMPLATES {
            assert!(!refused("tool", template, name), "{name:?} {template}");
        }
        // Not plain on Windows, where only ASCII is.
        if cfg!(windows) {
            for template in CODE_TEMPLATES {
                assert!(refused("tool", template, name), "{name:?} {template}");
            }
        }
    }
}

const DATA: &str = "tool $file";
const AFTER_AN_OPTION: &[&str] = &[
    "eslint --fix $file",
    "ruff check --fix $file",
    "mypy --strict $file",
    r#"sh -c "cat $file""#,
];

/// Whether `template` takes `<base>/<above>/project/<below>`, a repository when `repository`.
fn takes(above: &str, below: &str, repository: bool, template: &str) -> bool {
    let base = tempfile::tempdir().unwrap();
    let project = base.path().join(above).join("project");
    let file = project.join(below);
    std::fs::create_dir_all(file.parent().unwrap()).unwrap();
    std::fs::write(&file, "x").unwrap();
    if repository {
        std::fs::create_dir(project.join(".git")).unwrap();
    }
    inserted_name_refusal(
        &split_validation_command_argv(template),
        Path::new("tool"),
        file.to_str().unwrap(),
        &project,
    )
    .is_none()
}

#[test]
fn folder_names_above_a_repository_do_not_count() {
    let full_width = "a\u{ff02}b";
    // (folder above the project, taken in a repository after an option)
    for (above, taken) in [
        ("a (b)", true),
        ("o'brien", true),
        ("R&D", true),
        ("a;b", true),
        (full_width, true),
        // Still refused there: a folder unpacked below one may bring its own `.git`.
        ("a$(x)", false),
        ("a${x}", false),
        ("a`b", false),
    ] {
        assert!(takes(above, "a.py", true, DATA), "{above}");
        for template in AFTER_AN_OPTION {
            assert_eq!(
                takes(above, "a.py", true, template),
                taken,
                "{above} {template}"
            );
        }
        // Without a repository the whole path is judged, as before.
        let code_page = above == full_width && cfg!(windows);
        assert_eq!(takes(above, "a.py", false, DATA), !code_page, "{above}");
        for template in AFTER_AN_OPTION {
            let expected = above == full_width && !cfg!(windows);
            assert_eq!(
                takes(above, "a.py", false, template),
                expected,
                "{above} {template}"
            );
        }
    }
}

#[test]
fn folder_names_inside_a_repository_still_count() {
    for below in ["a (b)/x.py", "app/(group)/page.tsx", "a;b/x.py"] {
        assert!(takes("up", below, true, DATA), "{below}");
        for template in AFTER_AN_OPTION {
            assert!(!takes("up", below, true, template), "{below} {template}");
        }
    }
}

#[test]
fn the_outermost_repository_decides() {
    let base = tempfile::tempdir().unwrap();
    let inner = base.path().join("a;b").join("inner");
    std::fs::create_dir_all(inner.join(".git")).unwrap();
    std::fs::create_dir(base.path().join(".git")).unwrap();
    std::fs::write(inner.join("a.py"), "x").unwrap();
    let refusal = inserted_name_refusal(
        &split_validation_command_argv(AFTER_AN_OPTION[0]),
        Path::new("tool"),
        inner.join("a.py").to_str().unwrap(),
        &inner,
    );
    assert!(refusal.is_some());
}
