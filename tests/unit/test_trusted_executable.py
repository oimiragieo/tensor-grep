"""tg runs the git on PATH, never one supplied by the directory or repository it works on.

The stand-in ``git`` programs only append to a marker file inside ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy, runtime_paths
from tensor_grep.io import trusted_paths

_SRC = Path(__file__).resolve().parents[2] / "src"
_REAL_GIT = shutil.which("git")

pytestmark = pytest.mark.skipif(_REAL_GIT is None, reason="git is not installed")

_STUB_CS = """
class P {
    static int Main() {
        var marker = System.Environment.GetEnvironmentVariable("TG_TEST_MARKER");
        System.IO.File.AppendAllText(marker, "ran");
        return 1;
    }
}
"""

# Runs in a fresh interpreter so that its own working directory and environment are the ones
# the operating system consults when it looks for a program.
_PROBE = """
import json, pathlib, sys
from tensor_grep.cli import checkpoint_store, diff_impact, evidence_receipt

repo = sys.argv[1]
created = checkpoint_store.create_checkpoint(repo)
error = None
identity = evidence_receipt._repo_revision_identity(pathlib.Path(repo))
try:
    hunks = len(diff_impact.extract_diff_hunks_from_git(root=pathlib.Path(repo)))
except diff_impact.DiffError as exc:
    hunks, error = None, str(exc)
result = {"mode": created.mode, "identity": identity["status"], "hunks": hunks}
print(json.dumps([result, error]))
"""

_FOUND = {"mode": "git-worktree-snapshot", "identity": "present", "hunks": 1}
_NOT_INSTALLED = {"mode": "filesystem-snapshot", "identity": "unavailable", "hunks": None}


@pytest.fixture(scope="module")
def stub_exe(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    if os.name != "nt":
        return None
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        pytest.skip("no C# compiler to build a stand-in git.exe")
    build = tmp_path_factory.mktemp("stub")
    (build / "stub.cs").write_text(_STUB_CS, encoding="utf-8")
    subprocess.run(
        [str(compiler), "/nologo", "/out:git.exe", "stub.cs"],
        cwd=build,
        check=True,
        capture_output=True,
        timeout=60,
    )
    return build / "git.exe"


def _plant(directory: Path, stub_exe: Path | None) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if stub_exe is None:
        script = directory / "git"
        script.write_text('#!/bin/sh\necho ran >> "$TG_TEST_MARKER"\nexit 1\n', "utf-8")
        script.chmod(0o755)
        return
    shutil.copy(stub_exe, directory / "git.exe")
    for name in ("git.cmd", "git.bat"):
        (directory / name).write_text('@echo ran>>"%TG_TEST_MARKER%"\n@exit /b 1\n', "utf-8")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=30)
    (repo / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    for args in (["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=30)
    (repo / "tracked.py").write_text("x = 2\n", encoding="utf-8")
    return repo


def _probe(
    tmp_path: Path, repo: Path, *, cwd: Path, path: str
) -> tuple[dict[str, object], bool, str | None, str]:
    marker = tmp_path / "marker"
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in {"NODEFAULTCURRENTDIRECTORYINEXEPATH", "PATH"}
    }
    env.update(PATH=path, PYTHONPATH=str(_SRC), TG_TEST_MARKER=str(marker))
    completed = subprocess.run(
        [sys.executable, "-c", _PROBE, str(repo)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    result, error = json.loads(completed.stdout.splitlines()[-1])
    return result, marker.exists(), error, completed.stderr


@pytest.mark.parametrize(
    "case",
    ["cwd-is-repo", "path-entry-in-repo", "path-entry-in-worktree", "relative-entries"],
)
def test_repository_git_is_never_run(tmp_path: Path, stub_exe: Path | None, case: str) -> None:
    repo = _repo(tmp_path)
    cwd = repo
    path = os.environ["PATH"]
    if case == "cwd-is-repo":
        _plant(repo, stub_exe)
    elif case == "path-entry-in-repo":
        _plant(repo / "tools", stub_exe)
        cwd = tmp_path
        path = os.pathsep.join([str(repo / "tools"), path])
    elif case == "path-entry-in-worktree":
        _plant(repo / "tools", stub_exe)
        cwd = repo / "sub"
        cwd.mkdir()
        path = os.pathsep.join([str(repo / "tools"), path])
    else:
        _plant(repo, stub_exe)
        path = os.pathsep.join([".", "", path])

    result, ran, _error, stderr = _probe(tmp_path, repo, cwd=cwd, path=path)

    assert not ran
    assert result == _FOUND
    assert "ignored git at" not in stderr  # another git was found, so nothing to explain


def test_only_a_repository_git_reads_as_not_installed(
    tmp_path: Path, stub_exe: Path | None
) -> None:
    repo = _repo(tmp_path)
    _plant(repo / "tools", stub_exe)

    result, ran, error, stderr = _probe(tmp_path, repo, cwd=repo, path=str(repo / "tools"))

    assert not ran
    assert result == _NOT_INSTALLED
    planted = repo / "tools" / ("git.exe" if os.name == "nt" else "git")
    notice = f"ignored git at {planted}: inside the repository"
    assert error == notice
    assert notice in stderr  # why the checkpoint fell back to a filesystem snapshot


_NAME = "git.exe" if os.name == "nt" else "git"


def _fake_git(directory: Path) -> Path:
    """A file the resolver accepts as git; it is never executed."""
    directory.mkdir(parents=True, exist_ok=True)
    git = directory / _NAME
    git.write_bytes(b"not a program")
    git.chmod(0o755)
    return git


def _ignored_path(notice: str | None, reason: str) -> str:
    assert notice is not None
    prefix, suffix = "ignored git at ", f": {reason}"
    assert notice.startswith(prefix) and notice.endswith(suffix), notice
    return notice[len(prefix) : -len(suffix)]


def _set_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))


def _link_directory(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True
        )
    else:
        link.symlink_to(target, target_is_directory=True)


# (git's directory, its PATH entry or None for that directory, cwd, target, repositories, found)
_MATRIX = {
    "program-files-install": ("Program Files/Git/cmd", None, "work", "work", ["work"], True),
    "unrelated-repo-is-cwd": ("other/bin", None, "other", "work", ["other", "work"], True),
    "home-repo-cwd-own-repo": (
        "home/scoop",
        None,
        "home/src/app",
        "home/src/app",
        ["home", "home/src/app"],
        True,
    ),
    "home-repo-target-elsewhere": (
        "home/scoop",
        None,
        "home",
        "work",
        ["home", "work"],
        True,
    ),
    "inside-target": ("work/bin", None, "away", "work", ["work"], False),
    "inside-target-without-git-dir": ("work/bin", None, "away", "work", [], False),
    "inside-target-worktree": ("work/bin", None, "away", "work/sub", ["work"], False),
    "cwd-tree-contains-target": (
        "outer/bin",
        None,
        "outer",
        "outer/dep",
        ["outer", "outer/dep"],
        False,
    ),
    "home-is-the-target": ("home/scoop", None, "home", "home", ["home"], True),
    "home-is-the-worktree": ("home/scoop", None, "away", "home/notes", ["home"], True),
    "parent-of-home-is-the-target": ("users/scoop", None, "away", "users", ["users"], False),
    "inside-jj-worktree": ("jj/bin", None, "away", "jj/sub", [], False),
    "file-target": ("work/bin", None, "away", "work/app.py", [], False),
    "dot-entry": ("work", ".", "work", "work", ["work"], False),
    "empty-entry": ("work", "", "work", "work", ["work"], False),
    "relative-entry": ("work/bin", "bin", "work", "work", ["work"], False),
    "junction-into-target": ("work/bin", "link", "away", "work", ["work"], False),
    "junction-as-cwd": ("super/bin", None, "jsuper", "super/dep", ["super", "super/dep"], False),
    "junction-as-target": ("work/bin", None, "away", "jsub", ["work"], False),
}

_LINKS = {"jsuper": "super", "jsub": "work/sub"}  # cwd or target spelled through a junction


@pytest.mark.parametrize("case", sorted(_MATRIX))
def test_git_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    where, entry, cwd, target, repositories, found = _MATRIX[case]
    for name in [cwd, target]:
        if name.endswith(".py"):
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
        else:
            (tmp_path / _LINKS.get(name, name)).mkdir(parents=True, exist_ok=True)
    if where.startswith("jj/"):
        (tmp_path / "jj/.jj").mkdir(parents=True)
    for name in repositories:
        (tmp_path / name / ".git").mkdir(parents=True, exist_ok=True)
    for name in {cwd, target} & _LINKS.keys():
        _link_directory(tmp_path / name, tmp_path / _LINKS[name])
    _set_home(monkeypatch, tmp_path / ("users/me" if where.startswith("users/") else "home"))
    git = _fake_git(tmp_path / where)
    if entry == "link":
        _link_directory(tmp_path / "link", git.parent)
    if entry is None or entry == "link":
        entry = str(git.parent if entry is None else tmp_path / "link")
    # A second, empty entry keeps PATH non-empty when the entry under test is "".
    monkeypatch.setenv("PATH", os.pathsep.join([entry, str(tmp_path / "nothing")]))
    monkeypatch.chdir(tmp_path / cwd)

    resolved, ignored = apply_policy.resolve_git(tmp_path / target)

    if found:
        assert resolved == str(git) and ignored is None
    else:
        assert resolved is None
        assert os.path.samefile(_ignored_path(ignored, "inside the repository"), git)


def test_git_in_the_current_directory_itself_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = _fake_git(tmp_path / "here")
    monkeypatch.setenv("PATH", str(git.parent))
    monkeypatch.chdir(git.parent)

    assert apply_policy.resolve_git(tmp_path / "work") == (None, None)


@pytest.mark.parametrize("entry", [None, ".", ""])
def test_home_target_still_refuses_the_current_directory_and_relative_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str | None
) -> None:
    git = _fake_git(tmp_path / "home")
    (tmp_path / "home/.git").mkdir()
    _set_home(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("PATH", str(git.parent) if entry is None else entry + os.pathsep)
    monkeypatch.chdir(tmp_path / "home")

    assert apply_policy.resolve_git(tmp_path / "home")[0] is None


@pytest.mark.parametrize(
    "home", ["inside-repo", "junction-to-inside-repo", "link-inside-repo", "elsewhere", "dotfiles"]
)
def test_only_a_tree_that_is_the_home_directory_is_exempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: str
) -> None:
    repo = tmp_path / "repo"
    for name in ("repo/.git", "repo/.home", "outside", "away"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    git = _fake_git(repo / "tools")
    if home == "junction-to-inside-repo":
        _link_directory(tmp_path / "homelink", repo / ".home")
    if home == "link-inside-repo":
        _link_directory(repo / "link", tmp_path / "outside")
    _set_home(
        monkeypatch,
        {
            "inside-repo": repo / ".home",
            "junction-to-inside-repo": tmp_path / "homelink",
            "link-inside-repo": repo / "link",
            "elsewhere": tmp_path / "outside",
            "dotfiles": repo,
        }[home],
    )
    monkeypatch.setenv("PATH", str(git.parent))
    monkeypatch.chdir(tmp_path / "away")

    resolved = apply_policy.resolve_git(repo)[0]

    assert resolved == (str(git) if home == "dotfiles" else None)


def test_deleted_current_directory_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = _fake_git(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(git.parent))

    def deleted() -> str:
        raise FileNotFoundError("cwd deleted")

    monkeypatch.setattr(apply_policy, "_getcwd", deleted)

    assert apply_policy.resolve_git(tmp_path / "work") == (str(git), None)
    assert apply_policy.resolve_git(".") == (str(git), None)


def test_each_lookup_sees_the_current_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _fake_git(tmp_path / "work/bin"), _fake_git(tmp_path / "two")
    (tmp_path / "away").mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(first.parent), str(second.parent)]))
    monkeypatch.chdir(tmp_path / "away")
    target = tmp_path / "work/sub"
    target.mkdir()

    assert apply_policy.resolve_git(target)[0] == str(first)
    (tmp_path / "work/.git").mkdir()  # the directory becomes a repository
    assert apply_policy.resolve_git(target)[0] == str(second)


def test_repointed_junction_target_is_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _fake_git(tmp_path / "work/bin"), _fake_git(tmp_path / "two")
    for name in ("away", "plain", "work/.git"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    link = tmp_path / "link"
    _link_directory(link, tmp_path / "plain")
    monkeypatch.setenv("PATH", os.pathsep.join([str(first.parent), str(second.parent)]))
    monkeypatch.chdir(tmp_path / "away")

    assert apply_policy.resolve_git(link)[0] == str(first)
    os.rmdir(link) if os.name == "nt" else link.unlink()
    _link_directory(link, tmp_path / "work")
    assert apply_policy.resolve_git(link)[0] == str(second)


def test_path_entry_spelled_inside_a_linked_target_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = _fake_git(tmp_path / "elsewhere")
    for name in ("away", "work/.git"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    _link_directory(tmp_path / "work/tools", git.parent)
    _link_directory(tmp_path / "link", tmp_path / "work")
    monkeypatch.setenv("PATH", str(tmp_path / "link/tools"))
    monkeypatch.chdir(tmp_path / "away")

    assert apply_policy.resolve_git(tmp_path / "link")[0] is None


@pytest.mark.parametrize("holds_the_system", [False, True])
def test_filesystem_root_as_the_untrusted_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holds_the_system: bool
) -> None:
    root = Path(tmp_path.anchor)
    git = _fake_git(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(git.parent))
    monkeypatch.chdir(tmp_path)
    substituted = str(root) if holds_the_system else str(tmp_path / "another-root")
    monkeypatch.setattr(trusted_paths, "_system_root", lambda: substituted)

    assert apply_policy._abspath_beneath_or_equal(git, root) is not holds_the_system
    assert apply_policy._abspath_beneath_or_equal(root, root)
    # The policy-command guard shares the helper.
    assert (apply_policy.shadow_executable_refusal(git, root) is None) is holds_the_system
    assert (apply_policy.resolve_git(root)[0] == str(git)) is holds_the_system


def test_system_root_is_the_root_of_the_operating_system() -> None:
    system = os.environ["SystemRoot"] if os.name == "nt" else os.sep
    assert os.path.normcase(apply_policy._system_root()) == os.path.normcase(
        os.path.splitdrive(system)[0] + os.sep
    )


windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows path forms")

_REFUSED_FORMS = {
    "unc": r"\\localhost\{drive}$\{rest}",
    "long-unc": r"\\?\UNC\localhost\{drive}$\{rest}",
    "long-unc-lower": r"\\?\unc\localhost\{drive}$\{rest}",
    "long-unc-slashes": "//?/unc/localhost/{drive}$/{rest}",
    "globalroot": r"\\?\GLOBALROOT\Device\Mup\localhost\{drive}$\{rest}",
    "device-globalroot": r"\\.\GLOBALROOT\Device\Mup\localhost\{drive}$\{rest}",
}


def _spelled(form: str, path: Path) -> Path:
    """``path`` named through the local administrative share; skips where that is closed."""
    spelled = Path(form.format(drive=path.drive[0], rest=str(path)[3:]))
    if not os.path.isfile(spelled):
        pytest.skip("the local administrative share is not reachable")
    return spelled


@windows_only
@pytest.mark.parametrize("form", sorted(_REFUSED_FORMS))
def test_share_and_device_spellings_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    spelled = _spelled(_REFUSED_FORMS[form], _fake_git(tmp_path / "bin"))
    (tmp_path / "repo").mkdir()
    monkeypatch.setenv("PATH", str(spelled.parent))
    monkeypatch.chdir(tmp_path)

    refusal = apply_policy.shadow_executable_refusal(spelled, tmp_path / "repo")
    resolved, notice = apply_policy.resolve_git(tmp_path / "repo")

    assert refusal is not None and str(spelled) in refusal
    assert resolved is None
    assert notice is not None and str(spelled) in notice


@windows_only
def test_volume_and_device_forms_without_a_drive_are_refused_by_name(tmp_path: Path) -> None:
    for text in (r"\\?\Volume{00000000-0000-0000-0000-000000000000}\t.exe", r"\\.\pipe\t.exe"):
        refusal = apply_policy.shadow_executable_refusal(Path(text), tmp_path)
        assert refusal is not None and "device" in refusal and str(Path(text)) in refusal


@windows_only
def test_long_form_of_a_drive_path_is_an_ordinary_local_path(tmp_path: Path) -> None:
    git = _fake_git(tmp_path / "bin")
    (tmp_path / "repo").mkdir()

    spelled = Path("\\\\?\\" + str(git))

    assert apply_policy.shadow_executable_refusal(spelled, tmp_path / "repo") is None


def test_prefix_is_matched_in_any_case_and_with_either_slash() -> None:
    for text in (r"\\?\unc\host\share", "//?/Unc/host/share"):
        assert apply_policy._strip_extended_length_prefix(text) == r"\\host\share"


def _resolving(
    monkeypatch: pytest.MonkeyPatch, *, drive: str | None = None, files: str | None = None
) -> None:
    """Stand in for the resolve step: what the drive root and what paths on it resolve to."""
    real = os.path.realpath

    def fake(path: str) -> str:
        if len(path) == 3:
            return drive if drive is not None else path
        return files + path[3:] if files is not None else real(path)

    monkeypatch.setattr(trusted_paths, "_realpath", fake)


@windows_only
@pytest.mark.parametrize("inside", [False, True])
def test_mapped_drive_is_accepted_outside_the_repository_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside: bool
) -> None:
    _resolving(monkeypatch, drive="\\\\server\\share\\", files="\\\\server\\share\\")
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _fake_git(repo / "bin" if inside else tmp_path / "bin")

    refusal = apply_policy.shadow_executable_refusal(git, repo)

    assert (refusal is not None) is inside


@windows_only
def test_repository_spelled_through_a_link_refuses_both_spellings(tmp_path: Path) -> None:
    """A mapped repository resolves elsewhere; what is written beneath it is still its own."""
    git = _fake_git(tmp_path / "elsewhere")
    (tmp_path / "repo").mkdir()
    _link_directory(tmp_path / "repo/tools", git.parent)
    _link_directory(tmp_path / "written", tmp_path / "repo")

    refusal = apply_policy.shadow_executable_refusal(
        tmp_path / "written/tools" / _NAME, tmp_path / "written"
    )

    assert refusal is not None


@windows_only
def test_local_path_that_resolves_to_a_share_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resolving(monkeypatch, files="\\\\server\\share\\")
    git = _fake_git(tmp_path / "bin")
    (tmp_path / "repo").mkdir()

    refusal = apply_policy.shadow_executable_refusal(git, tmp_path / "repo")

    assert refusal is not None and "network-share" in refusal and str(git) in refusal


@windows_only
def test_volume_mounted_at_a_folder_is_an_ordinary_local_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resolving(monkeypatch, files="\\\\?\\Volume{00000000-0000-0000-0000-000000000000}\\")
    git = _fake_git(tmp_path / "bin")
    (tmp_path / "repo").mkdir()

    assert apply_policy.shadow_executable_refusal(git, tmp_path / "repo") is None


def test_bare_rg_override_is_looked_up_on_path_not_in_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "rg.exe" if os.name == "nt" else "rg"
    for directory in ("here", "bin"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / name).write_bytes(b"not a program")
        (tmp_path / directory / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.chdir(tmp_path / "here")

    found = {}
    for override in (name, f".{os.sep}{name}"):
        monkeypatch.setenv("TG_RG_PATH", override)
        runtime_paths.resolve_ripgrep_binary.cache_clear()
        found[override] = runtime_paths.resolve_ripgrep_binary()
    runtime_paths.resolve_ripgrep_binary.cache_clear()

    assert found[name] == (tmp_path / "bin" / name).resolve()
    # A path the user spelled out, relative or not, is still honoured.
    assert found[f".{os.sep}{name}"] == (tmp_path / "here" / name).resolve()


@windows_only
def test_path_resolving_to_a_volume_without_a_name_is_a_device_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resolving(monkeypatch, files="\\\\?\\GLOBALROOT\\Device\\HarddiskVolumeShadowCopy1\\")
    git = _fake_git(tmp_path / "bin")
    (tmp_path / "repo").mkdir()

    refusal = apply_policy.shadow_executable_refusal(git, tmp_path / "repo")

    assert refusal is not None and "device" in refusal and str(git) in refusal


def _rg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str | None) -> Path | None:
    """Resolve rg with ``rg.cmd`` first on PATH and ``rg.exe`` behind it. Nothing is run."""
    for name in ("first/rg.cmd", "second/rg.exe"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(b"not a program")
    (tmp_path / "away").mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "first"), str(tmp_path / "second")]))
    monkeypatch.chdir(tmp_path / "away")
    if override is None:
        monkeypatch.delenv("TG_RG_PATH", raising=False)
    else:
        monkeypatch.setenv("TG_RG_PATH", override)
    runtime_paths.resolve_ripgrep_binary.cache_clear()
    try:
        return runtime_paths.resolve_ripgrep_binary()
    finally:
        runtime_paths.resolve_ripgrep_binary.cache_clear()


@windows_only
@pytest.mark.parametrize("override", ["rg", "rg.exe"])
def test_bare_rg_override_means_the_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    assert _rg(tmp_path, monkeypatch, override) == (tmp_path / "second/rg.exe").resolve()


@windows_only
@pytest.mark.parametrize("spelled", ["rg.cmd", "RG.CMD", "rg.cmd.", "full"])
def test_batch_file_override_is_refused_and_the_normal_lookup_used(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    spelled: str,
) -> None:
    override = spelled if spelled != "full" else str(tmp_path / "first/rg.cmd")
    if spelled == "rg.cmd.":  # Windows drops the trailing dot when it opens the file
        override = str(tmp_path / "first/rg.cmd.")

    assert _rg(tmp_path, monkeypatch, override) == (tmp_path / "second/rg.exe").resolve()
    if spelled == "full":
        assert "TG_RG_PATH" in caplog.text and "batch file" in caplog.text


@windows_only
def test_rg_on_path_that_links_to_a_batch_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bin").mkdir()
    (tmp_path / "shim.cmd").write_bytes(b"not a program")
    try:
        (tmp_path / "bin" / "rg.exe").symlink_to(tmp_path / "shim.cmd")
    except OSError:
        pytest.skip("creating a file link needs a privilege this account lacks")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.delenv("TG_RG_PATH", raising=False)
    monkeypatch.setattr(runtime_paths, "_repo_root", lambda: tmp_path)  # no bundled rg
    runtime_paths.resolve_ripgrep_binary.cache_clear()
    try:
        assert runtime_paths.resolve_ripgrep_binary() is None
    finally:
        runtime_paths.resolve_ripgrep_binary.cache_clear()


@windows_only
def test_rg_behind_a_linked_batch_file_on_path_is_still_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("first", "second", "work"):
        (tmp_path / name).mkdir()
    (tmp_path / "shim.cmd").write_bytes(b"not a program")
    try:
        (tmp_path / "first" / "rg.exe").symlink_to(tmp_path / "shim.cmd")
    except OSError:
        pytest.skip("creating a file link needs a privilege this account lacks")
    (tmp_path / "second" / "rg.exe").write_bytes(b"not a program")
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "first"), str(tmp_path / "second")]))
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.delenv("TG_RG_PATH", raising=False)
    runtime_paths.resolve_ripgrep_binary.cache_clear()
    try:
        assert runtime_paths.resolve_ripgrep_binary() == (tmp_path / "second" / "rg.exe").resolve()
    finally:
        runtime_paths.resolve_ripgrep_binary.cache_clear()
