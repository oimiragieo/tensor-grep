"""Source in folders skipped by name, and which files ignore rules and globs select."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.io.directory_scanner import DirectoryScanner

SOURCE = "x = 1\n"
CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"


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
        {"target/k.py": SOURCE, "target/CACHEDIR.TAG": CACHE_TAG, ".gitignore": "*.TAG\n"},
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


@pytest.mark.parametrize("hidden", ["build/k.py", "build/build/k.py"])
def test_ruleset_scan_glob_limits_which_skipped_folders_count(tmp_path, hidden):
    _write(tmp_path, "src/ok.py", text=SOURCE)
    _write(tmp_path, hidden, text=SOURCE)

    assert _scan(tmp_path, "--glob", "src/**")[0] == 0
    assert _scan(tmp_path, "--glob", "build/**", "--glob", "src/**")[0] == 2


def test_a_glob_that_overrides_an_ignore_file_also_counts_in_a_skipped_folder(tmp_path):
    _write(tmp_path, "ok.py", "build/k.py", text=SOURCE)
    _write(tmp_path, ".gitignore", text="*.py\n")

    code, payload = _scan(tmp_path, "--glob", "*.py")

    assert code == 2
    assert "build" in payload["remediation"]


def test_a_large_ignore_file_that_does_not_apply_leaves_the_scan_complete(tmp_path):
    repo = tmp_path / "repo"
    _write(repo, "proj/ok.py", text=SOURCE)
    _write(repo, ".git/HEAD", text="ref: refs/heads/main\n")
    _write(tmp_path, ".gitignore", ".ignore", text="x\n" * 100)
    _write(repo, ".ignore", text="x\n" * 100)
    scanner = DirectoryScanner(SearchConfig(ast=True), gitignore_max_bytes=50)

    assert [Path(p).name for p in scanner.walk(str(repo / "proj"))] == ["ok.py"]
    assert not scanner.gitignore_truncated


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


def test_a_structural_scan_reads_parent_gitignore_only_inside_the_repository(tmp_path):
    repo = tmp_path / "repo"
    _write(repo, "proj/cfg.py", "proj/dot.py", "proj/rgdot.py", "proj/gen.py")
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("cfg.py\n", encoding="utf-8")  # above the repository
    (repo / ".ignore").write_text("dot.py\n", encoding="utf-8")
    (repo / ".rgignore").write_text("rgdot.py\n", encoding="utf-8")
    (repo / ".gitignore").write_text("gen.py\n", encoding="utf-8")

    assert _walk(repo, "proj", ast=True) == ["cfg.py", "dot.py", "rgdot.py"]
    assert _walk(repo, "proj") == ["cfg.py"]  # text search: as rg


def test_a_structural_scan_outside_a_repository_reads_no_parent_ignore_file(tmp_path):
    _write(tmp_path, "proj/cfg.py")
    for name in (".gitignore", ".ignore", ".rgignore"):
        (tmp_path / name).write_text("cfg.py\n", encoding="utf-8")
    if any((parent / ".git").exists() for parent in (tmp_path, *tmp_path.parents)):
        pytest.skip("the temporary folder is inside a repository")

    assert _walk(tmp_path, "proj", ast=True) == ["cfg.py"]


@pytest.mark.parametrize("ast", [False, True], ids=["text", "structural"])
def test_a_private_snapshot_reads_no_ignore_file_above_it(tmp_path, ast):
    _write(tmp_path, "tensor-grep-mcp-scan-x/a.py", "tensor-grep-mcp-scan-x/sub/b.py")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("*\n", encoding="utf-8")
    (tmp_path / ".ignore").write_text("*\n", encoding="utf-8")

    assert _walk(tmp_path, "tensor-grep-mcp-scan-x", ast=ast) == ["a.py", "sub/b.py"]
    assert _walk(tmp_path, "tensor-grep-mcp-scan-x/sub", ast=ast) == ["b.py"]


@pytest.mark.skipif(not shutil.which("rg"), reason="the Python path needs the native extension")
def test_mcp_text_search_reads_no_ignore_file_above_its_snapshot(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_server

    _write(tmp_path, "proj/a.py")
    (tmp_path / "temp").mkdir()
    (tmp_path / ".ignore").write_text("*.py\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path / "proj"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))

    assert "a.py" in mcp_server.tg_search(pattern="needle", path=str(tmp_path / "proj"))


def _scan_paths(*args: object) -> tuple[int, str]:
    result = CliRunner().invoke(
        app,
        ["scan", "--ruleset", "secrets-basic", "--filter", "aws-secret", *map(str, args)],
    )
    return result.exit_code, result.output


def test_a_skipped_folder_that_is_itself_scanned_is_not_reported(tmp_path):
    _write(tmp_path, "ok.py", "build/k.py", text=SOURCE)

    code, output = _scan_paths("--path", tmp_path, "--allow-broad-generated-scan")
    assert code == 2 and "--glob '!build'" in output, output
    assert _scan_paths(tmp_path, tmp_path / "build", "--allow-broad-generated-scan")[0] == 0
    assert _scan_paths("--path", tmp_path, "--glob", "!build")[0] == 0


def test_a_skipped_folder_that_is_a_link_is_not_looked_into(tmp_path):
    _write(tmp_path, "outside/k.py", "proj/ok.py")
    link = tmp_path / "proj" / "dist"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(tmp_path / "outside"), str(link))
    else:
        link.symlink_to(tmp_path / "outside", target_is_directory=True)

    code, output = _scan_paths("--path", tmp_path / "proj")

    assert code == 0, output


@pytest.mark.parametrize(
    ("name", "text", "extra", "code"),
    [
        ("dist/readme.md", "# hi\n", [], 0),
        ("dist/logo.png", "\x89PNG\x00\x00", [], 0),
        ("dist/config.json", "{}\n", [], 2),
        ("dist/app.js", "x\n", ["--language", "python"], 0),
        ("dist/app.js", "x\n", [], 2),
    ],
)
def test_only_files_a_rule_would_read_count(tmp_path, name, text, extra, code):
    _write(tmp_path, "ok.py", text=SOURCE)
    _write(tmp_path, name, text=text)

    actual, output = _scan_paths("--path", tmp_path, *extra)

    assert actual == code, output


def test_a_byte_order_mark_in_an_ignore_file_is_not_part_of_the_pattern(tmp_path):
    _write(tmp_path, "gen/s.py", "k.py")
    (tmp_path / ".gitignore").write_text("gen/\n", encoding="utf-8-sig")

    assert [n for n in _walk(tmp_path) if not n.startswith(".")] == ["k.py"]


@pytest.mark.parametrize("name", ["dist/.gitkeep", "dist/.gitignore", "build/x/.keep"])
def test_find_ignores_placeholder_files(tmp_path, name):
    _write(tmp_path, "ok.py", text="def plan():\n    return 1\n")
    _write(tmp_path, name, text="")

    result = CliRunner().invoke(app, ["find", "plan", str(tmp_path), "--json"])

    assert "skips these folders by name" not in result.output


# Expected lists are what `rg --files <globs>` prints for the same tree.
@pytest.mark.parametrize(
    "globs", [["!gen/", "gen", "*.py"], ["!gen", "*.py", "gen"]], ids=["dir-only", "plain"]
)
def test_a_later_glob_reopens_an_excluded_folder_and_all_below(tmp_path, globs):
    _write(tmp_path, "gen/s.py", "gen/a/t.py", "gen/gen/u.py", "sub/gen/v.py", "sub/w.py")

    assert _walk(tmp_path, glob=globs) == [
        "gen/a/t.py",
        "gen/gen/u.py",
        "gen/s.py",
        "sub/gen/v.py",
        "sub/w.py",
    ]


@pytest.mark.parametrize("command", ["scan", "find"])
def test_more_than_five_skipped_folders_are_counted(tmp_path, command):
    _write(tmp_path, "ok.py", *(f"p{i}/build/plan.py" for i in range(7)), text=SOURCE)

    if command == "scan":
        output = _scan_paths("--path", tmp_path)[1]
    else:
        output = CliRunner().invoke(app, ["find", "plan", str(tmp_path), "--json"]).output

    assert "and 2 more" in output, output


@pytest.mark.parametrize("command", ["scan", "find"])
def test_a_cache_tag_without_its_signature_does_not_count(tmp_path, command):
    _write(tmp_path, "ok.py", "build/plan.py", text=SOURCE)
    _write(tmp_path, "build/CACHEDIR.TAG", text="notes\n")

    if command == "scan":
        assert _scan_paths("--path", tmp_path)[0] == 2
    else:
        result = CliRunner().invoke(app, ["find", "plan", str(tmp_path), "--json"])
        assert "skips these folders by name" in result.output


def test_a_double_star_folder_pattern_also_excludes_a_folder_of_the_same_name_inside(tmp_path):
    _write(tmp_path, "gen/gen/keep.log", "keep.log")
    (tmp_path / ".gitignore").write_text("**/gen/**\n", encoding="utf-8")

    assert [n for n in _walk(tmp_path) if not n.startswith(".")] == ["keep.log"]


def test_only_a_real_git_folder_or_worktree_file_marks_a_repository(tmp_path):
    for name, made in (
        ("empty-dir", "dir"),
        ("empty-file", "file"),
        ("repo", "head"),
        ("tree", "gitdir"),
    ):
        top = tmp_path / name
        _write(top, "proj/cfg.py")
        (top / ".gitignore").write_text("cfg.py\n", encoding="utf-8")
        if made in ("dir", "head"):
            (top / ".git").mkdir()
            if made == "head":
                (top / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        else:
            text = "gitdir: ../elsewhere\n" if made == "gitdir" else ""
            (top / ".git").write_text(text, encoding="utf-8")

    for name in ("empty-dir", "empty-file"):
        assert _walk(tmp_path / name, "proj", ast=True) == ["cfg.py"], name
    for name in ("repo", "tree"):
        assert _walk(tmp_path / name, "proj", ast=True) == [], name


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes need POSIX")
def test_a_named_pipe_in_a_skipped_folder_does_not_hang_the_scan(tmp_path):
    _write(tmp_path, "ok.py", text=SOURCE)
    (tmp_path / "build").mkdir()
    os.mkfifo(tmp_path / "build" / "pipe.py")

    # A separate process, so that a regression times out here instead of hanging the suite.
    done = subprocess.run(
        [
            *(sys.executable, "-c", "from tensor_grep.cli.main import app; app()", "scan"),
            *("--ruleset", "secrets-basic", "--filter", "aws-secret", "--path", str(tmp_path)),
        ],
        capture_output=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stdout + done.stderr


def test_a_passed_folder_is_reported_when_none_of_its_files_were_scanned(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    _write(proj, "ok.py", "build/k.py", text=SOURCE)
    (tmp_path / "other").mkdir()
    monkeypatch.chdir(tmp_path / "other")

    code, output = _scan_paths(proj, proj / "build", "--glob", "build/**", "--glob", "ok.py")

    assert code == 2 and "skips these folders by name" in output, output


def test_a_character_class_that_looks_like_a_group_keeps_its_meaning(tmp_path):
    _write(tmp_path, "ab", "k.py")
    (tmp_path / ".gitignore").write_text("[(?P<a>]b\n", encoding="utf-8")

    assert [n for n in _walk(tmp_path) if not n.startswith(".")] == ["k.py"]


def test_a_cache_tag_that_is_a_link_does_not_count(tmp_path):
    _write(tmp_path, "proj/ok.py", "proj/build/k.py", text=SOURCE)
    _write(tmp_path, "real.tag", text=CACHE_TAG)
    try:
        (tmp_path / "proj" / "build" / "CACHEDIR.TAG").symlink_to(tmp_path / "real.tag")
    except OSError:
        pytest.skip("creating a file link is not permitted here")

    code, output = _scan_paths("--path", tmp_path / "proj")

    assert code == 2, output
