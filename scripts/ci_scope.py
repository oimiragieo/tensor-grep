"""Skip expensive CI only on known, nonempty documentation or npm diffs."""

import os
from pathlib import Path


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


if __name__ == "__main__":
    from benchmark_change_scope import _decision

    paths = changed_paths()
    code = requires_code(paths)
    docs = not paths or any(is_doc(p) for p in paths)
    npm = any(p.startswith("npm/") for p in paths)
    for key, value in {
        "code": code,
        "docs": docs,
        "npm": npm,
        "benchmark": code and _decision(),
    }.items():
        print(f"{key}={str(value).lower()}")
