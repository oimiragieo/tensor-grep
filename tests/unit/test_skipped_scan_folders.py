"""Source in folders skipped by name, and which files ignore rules and globs select."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.io.directory_scanner import DirectoryScanner

SOURCE = "x = 1\n"


def _write(root: Path, *names: str, text: str = "needle\n") -> None:
    for name in names:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _walk(root: Path, sub: str = "", **config) -> list[str]:
    base = root / sub if sub else root
    return sorted(
        Path(found).relative_to(base).as_posix()
        for found in DirectoryScanner(SearchConfig(**config)).walk(str(base))
    )


def test_text_search_reads_folders_that_no_ignore_file_excludes(tmp_path):
    _write(tmp_path, "build/a.py", "src/target/b.py", "dist/c.js", "node_modules/d.js")

    assert _walk(tmp_path) == [
        "build/a.py",
        "dist/c.js",
        "node_modules/d.js",
        "src/target/b.py",
    ]


def _scan(root: Path, *extra: str) -> tuple[int, dict]:
    result = CliRunner().invoke(
        app,
        [
            *("scan", "--ruleset", "secrets-basic", "--path", str(root), "--json"),
            # A regex-only rule: no ast-grep needed.
            *("--filter", "aws-secret", *extra),
        ],
    )
    return result.exit_code, json.loads(result.stdout)


@pytest.mark.parametrize(
    "folder", ["build", "src/target", "lib/dist", "build/build", "pkg/coverage"]
)
def test_ruleset_scan_names_a_skipped_source_folder(tmp_path, folder):
    _write(tmp_path, "ok.py", text=SOURCE)
    _write(tmp_path, f"{folder}/k.py", text=SOURCE)

    code, payload = _scan(tmp_path)

    assert code == 2, payload
    assert payload["partial_reason"] == "coverage_gap"
    assert folder.split("/build")[0] in payload["remediation"]
    assert "skips these folders by name" in payload["remediation"]


@pytest.mark.parametrize(
    "files",
    [
        {"node_modules/k.py": SOURCE, ".venv/k.py": SOURCE},
        {"build/k.py": SOURCE, ".gitignore": "build/\n"},
        {"build/k.py": SOURCE, ".gitignore": "*.py\n!ok.py\n"},
        {"target/k.py": SOURCE, "target/CACHEDIR.TAG": "Signature\n", ".gitignore": "*.TAG\n"},
        {"build/empty/.keep": ""},
    ],
    ids=["dependencies", "ignored-folder", "ignored-files", "cache-tag", "no-files"],
)
def test_ruleset_scan_stays_complete(tmp_path, files):
    _write(tmp_path, "ok.py", text=SOURCE)
    for name, text in files.items():
        _write(tmp_path, name, text=text)

    code, payload = _scan(tmp_path)

    assert code == 0, payload
    assert "partial" not in payload


@pytest.mark.parametrize("output", [[], ["--json"], ["--sarif"]], ids=["text", "json", "sarif"])
@pytest.mark.parametrize("beside", [["ok.py"], []], ids=["with-other-code", "only-skipped-code"])
def test_every_scan_output_reports_a_skipped_folder(tmp_path, output, beside):
    _write(tmp_path, *beside, "build/k.py", text=SOURCE)

    result = CliRunner().invoke(
        app,
        [
            *("scan", "--ruleset", "secrets-basic", "--path", str(tmp_path)),
            *("--filter", "aws-secret", *output),
        ],
    )

    assert result.exit_code == 2, result.output
    if output != ["--sarif"]:
        assert "skips these folders by name: build" in result.output
        return
    invocation = json.loads(result.stdout)["runs"][0]["invocations"][0]
    assert invocation["executionSuccessful"] is False
    assert "skips these folders by name: build" in json.dumps(invocation)


def test_ruleset_scan_glob_limits_which_skipped_folders_count(tmp_path):
    _write(tmp_path, "src/ok.py", text=SOURCE)
    _write(tmp_path, "build/k.py", text=SOURCE)

    assert _scan(tmp_path, "--glob", "src/**")[0] == 0
    assert _scan(tmp_path, "--glob", "build/**", "--glob", "src/**")[0] == 2


@pytest.mark.parametrize(
    ("files", "named"),
    [
        (["build/plan.py"], True),
        (["src/target/plan.py"], True),
        (["coverage/plan.py"], True),
        (["node_modules/plan.py", "vendor/plan.py"], False),
    ],
)
def test_find_names_a_skipped_source_folder(tmp_path, files, named):
    _write(tmp_path, "ok.py", *files, text="def plan():\n    return 1\n")

    result = CliRunner().invoke(app, ["find", "plan", str(tmp_path), "--json"])

    assert ("skips these folders by name" in result.output) is named
    if named:
        assert result.exit_code == 2, result.output


_GLOB_TREE = ("a.log", "b.txt", "gen/s.py", "gen/a/t.py", "logs/c.log")


# Expected lists are what `rg -l needle <globs>` prints for the same tree.
@pytest.mark.parametrize(
    ("globs", "expected"),
    [
        (["*.log"], ["a.log", "logs/c.log"]),
        (["gen/**"], []),
        (["gen"], []),
        (["gen/"], []),
        (["*"], ["a.log", "b.txt", "gen/a/t.py", "gen/s.py", "logs/c.log"]),
        (["!gen"], ["b.txt"]),
        (["!gen", "*.py"], []),
        (["!logs", "*.log"], ["a.log"]),
        (["gen", "*.py"], ["gen/a/t.py", "gen/s.py"]),
    ],
)
def test_globs_override_ignore_files_as_rg_does(tmp_path, globs, expected):
    _write(tmp_path, *_GLOB_TREE)
    (tmp_path / ".gitignore").write_text("", encoding="utf-8")
    (tmp_path / ".ignore").write_text("*.log\ngen/\n", encoding="utf-8")

    assert [name for name in _walk(tmp_path, glob=globs) if not name.startswith(".")] == expected


def test_subfolder_search_reads_parent_ignore_files(tmp_path):
    repo = tmp_path / "repo"
    _write(repo, "pkg/k.py", "pkg/gen/s.py", "pkg/a.tmp", "pkg/b.dat", "pkg/c.out", "pkg/d.up")
    (repo / ".git").mkdir()
    (repo / ".gitignore").write_text("gen/\n/pkg/*.tmp\n", encoding="utf-8")
    (repo / ".ignore").write_text("*.dat\n", encoding="utf-8")
    (repo / ".rgignore").write_text("*.out\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("*.py\n", encoding="utf-8")  # above the repository
    (tmp_path / ".ignore").write_text("*.up\n", encoding="utf-8")  # .ignore has no such limit

    assert _walk(repo, "pkg") == ["k.py"]
    assert _walk(repo, "pkg", no_ignore_vcs=True) == ["a.tmp", "gen/s.py", "k.py"]
    assert _walk(repo, "pkg", no_ignore_parent=True) == [
        "a.tmp",
        "b.dat",
        "c.out",
        "d.up",
        "gen/s.py",
        "k.py",
    ]


def test_an_ignored_folder_given_as_path_is_still_searched(tmp_path):
    _write(tmp_path, "gen/s.py")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("gen/\n", encoding="utf-8")

    assert _walk(tmp_path, "gen") == ["s.py"]


def test_gitignore_above_a_folder_outside_a_repository_is_not_read(tmp_path):
    _write(tmp_path, "pkg/k.py")
    (tmp_path / ".gitignore").write_text("*.py\n", encoding="utf-8")
    if any((parent / ".git").exists() for parent in (tmp_path, *tmp_path.parents)):
        pytest.skip("the temporary folder is inside a repository")

    assert _walk(tmp_path, "pkg") == ["k.py"]
