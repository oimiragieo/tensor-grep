"""Rebuild tests/windows_shard_durations.json from a CI run's Windows timing data.

    gh run download <run-id> -p "pytest-timings-windows-*" -D <dir>
    python scripts/refresh_shard_durations.py <dir>

Accepts junit XML files or raw job logs from ``pytest -v``; directories are searched for both.
"""

import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime
from pathlib import Path

OUTPUT = Path(__file__).resolve().parents[1] / "tests" / "windows_shard_durations.json"
RESULT = re.compile(
    r"^(\S+?)Z (tests/\S+?\.py)::.* (?:PASSED|SKIPPED|FAILED|XFAIL|XPASS|ERROR) +\["
)
START = re.compile(r"^(\S+?)Z collecting \.\.\. collected")


def module_seconds(path: Path) -> dict[str, float]:
    totals: defaultdict[str, float] = defaultdict(float)
    if path.suffix == ".xml":
        for case in ET.parse(path).iter("testcase"):
            if module := case.get("file"):
                totals[module.replace("\\", "/")] += float(case.get("time", 0))
        return totals
    previous = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if match := START.match(line) or RESULT.match(line):
            now = datetime.fromisoformat(match[1][:26])
            if match.re is RESULT and previous:
                totals[match[2]] += (now - previous).total_seconds()
            previous = now
    return totals


def merge(paths: list[Path]) -> dict[str, float]:
    """Mean seconds per module; modules under 1s are left to the default weight."""
    samples: defaultdict[str, list[float]] = defaultdict(list)
    for path in paths:
        for module, seconds in module_seconds(path).items():
            samples[module].append(seconds)
    means = {module: sum(values) / len(values) for module, values in samples.items()}
    return {module: round(value, 1) for module, value in sorted(means.items()) if value >= 1}


def main(arguments: list[str]) -> int:
    paths = [
        found
        for argument in map(Path, arguments)
        for found in (sorted(argument.rglob("*")) if argument.is_dir() else [argument])
        if found.suffix in {".xml", ".log"}
    ]
    durations = merge(paths)
    if not durations:
        print("No timing data found", file=sys.stderr)
        return 1
    OUTPUT.write_text(json.dumps(durations, indent=0) + "\n", encoding="utf-8", newline="\n")
    print(f"Wrote {len(durations)} modules from {len(paths)} files to {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
