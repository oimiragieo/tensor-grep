"""Skip expensive CI on documentation or npm diffs, a tree its pull request passed, or a release PR."""

import os
import sys
import tomllib
from pathlib import Path

GITHUB_ACTIONS_APP = 15368


def is_doc(path: str) -> bool:
    return path.endswith(".md") and (
        "/" not in path
        or path.startswith(".claude/skills/")
        or (path.startswith("docs/") and not path.startswith("docs/audits/"))
    )


def requires_code(paths: list[str]) -> bool:
    return not paths or any(not (is_doc(p) or p.startswith("npm/")) for p in paths)


def changed_paths() -> list[str]:
    from benchmark_change_scope import _git, _valid_sha

    base, head = os.getenv("BASE"), os.getenv("HEAD_SHA")
    if not _valid_sha(base) or not _valid_sha(head):
        return []
    separator = "..." if os.environ["GITHUB_EVENT_NAME"] == "pull_request" else ".."
    data = _git(
        Path.cwd(), "diff", "--name-only", "-z", "--no-renames", f"{base}{separator}{head}", "--"
    )
    if not data:
        return []
    return os.fsdecode(data).rstrip("\0").split("\0")


def is_release_pull(paths: list[str]) -> bool:
    """A release PR that only changes the version. `tested_pull` makes its merge run everything."""
    from benchmark_change_scope import _only_the_version_differs

    base, head = os.getenv("BASE"), os.getenv("HEAD_SHA")
    return (
        os.getenv("GITHUB_EVENT_NAME") == "pull_request"
        and os.getenv("GITHUB_HEAD_REF") == "automation/release"
        and _only_the_version_differs(
            Path.cwd(), str(base), str(head), [p for p in paths if not is_doc(p)]
        )
    )


def tested_pull() -> int | None:
    """The pull request whose required checks passed on this push's exact tree, if certain."""
    from benchmark_change_scope import _git, _valid_sha
    from verify_github_release_assets import _github_json

    before, sha, token = os.getenv("BASE"), os.getenv("HEAD_SHA"), os.getenv("GH_TOKEN")
    if os.getenv("GITHUB_EVENT_NAME") != "push" or not token:
        return None
    if not _valid_sha(before) or not _valid_sha(sha):
        return None
    root = Path.cwd()
    try:
        api = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/commits"
        [pull] = _github_json(f"{api}/{sha}/pulls", token)
        number, head = int(pull["number"]), pull["head"]["sha"]
        # Publishing runs always test what they publish: a merged release PR, any push while the
        # current version has no tag, because that push can recover it, and a rerun of that push,
        # whose first attempt tagged this commit.
        version = tomllib.loads(Path("pyproject.toml").read_text("utf-8"))["project"]["version"]
        if pull["head"]["ref"] == "automation/release":
            return None
        released = _git(root, "rev-parse", "--verify", f"refs/tags/v{version}^{{commit}}")
        if not released or released.decode().strip() == sha:
            return None
        checks = _github_json(f"{api}/{head}/check-runs?check_name=ci-required", token)
        runs = [(run["conclusion"], run["app"]["id"]) for run in checks["check_runs"]]
        if set(runs) != {("success", GITHUB_ACTIONS_APP)}:
            return None
        # PR checks run on the head merged into main. That is the head's own tree only when the
        # head already contains main.
        _git(root, "fetch", "--quiet", "--no-tags", "origin", f"refs/pull/{number}/head")
        if _git(root, "merge-base", "--is-ancestor", before, head) is None:
            return None
        trees = _git(root, "rev-parse", f"{sha}^{{tree}}", f"{head}^{{tree}}")
        return number if trees and len(set(trees.split())) == 1 else None
    except Exception as error:  # An unreadable answer must run the tests, not fail the push.
        print(f"Cannot tell whether this tree was tested: {error!r}", file=sys.stderr)
        return None


if __name__ == "__main__":
    from benchmark_change_scope import _decision

    paths = changed_paths()
    code = requires_code(paths) and not is_release_pull(paths)
    if code and (pull := tested_pull()):
        print(f"::notice::Code jobs skipped: #{pull} passed them on this tree", file=sys.stderr)
        code = False
    docs = not paths or any(is_doc(p) for p in paths)
    npm = any(p.startswith("npm/") for p in paths)
    for key, value in {
        "code": code,
        "docs": docs,
        "npm": npm,
        "benchmark": code and _decision(),
    }.items():
        print(f"{key}={str(value).lower()}")
