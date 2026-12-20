from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT / "src"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
IS_WINDOWS = os.name == "nt"
ARTIFACT_TAIL_LINE_LIMIT = 20
ARTIFACT_TAIL_LINE_CHAR_LIMIT = 4000

from agent_readiness_state_lsp import (  # noqa: E402
    StateLspReadinessError,
    StateLspReadinessSkip,
    build_readiness_summary,
    extract_nested_skipped_count,
    run_state_and_lsp_integrity_checks,
    state_and_lsp_integrity_budget_s,
)

from tensor_grep.cli.dogfood import _isolated_subprocess_env  # noqa: E402
from tensor_grep.cli.progress import (  # noqa: E402
    PROGRESS_MODES,
    ProgressReporter,
    positive_progress_interval_s,
)
from tensor_grep.cli.runtime_paths import resolve_native_tg_binary  # noqa: E402


class ReadinessError(RuntimeError):
    """Raised when an agent-readiness check returns invalid output."""


class ReadinessSkip(ReadinessError):
    """Raised when a readiness check cannot run in the current environment."""


Validator = Callable[[str, Path, str], None]


class Check(NamedTuple):
    name: str
    command: list[str]
    description: str
    timeout_s: int = 60
    validator: Validator | None = None
    required: bool = True
    skip_error_patterns: tuple[str, ...] = ()
    # A101: opt-in bounded retry for a TIMED-OUT probe only. Never retries a non-zero
    # exit or a validator failure -- a wrong version must fail on the first attempt.
    # Default 0 so a blanket retry can never mask a real regression.
    retry_on_timeout: int = 0
    # dogfood v1.122.1 remediation slice 1: a validator-only check (command=[]) issues its
    # own subprocess calls inside the validator, so `timeout_s` alone under-declares its real
    # worst case. `budget_s`, when set, is the declared worst-case wall time an OUTER caller
    # (tg dogfood) must budget for this check; it is derived from the validator's own case
    # list, never hand-typed. `effective_budget_s` below is what callers should sum.
    budget_s: float | None = None


# A101 (codex W2A-01): retry_on_timeout is caller-controlled, so the runner clamps it at
# this ceiling -- otherwise an oversized value multiplies the probe timeout into an
# effectively infinite readiness hang. 3 is deliberately small: the point of the field
# is distinguishing a transient timeout from a persistent hang, not burn-in testing.
_MAX_TIMEOUT_RETRIES = 3

# The per-subprocess timeout every validator-only check's own case loop uses (see
# `validate_public_search_advertised_flag_sweep` and `validate_windows_launcher_quoted_patterns`).
# One named constant so a validator's declared `budget_s` is derived FROM the same number its
# subprocess calls are bounded by, instead of two independently-typed literals drifting apart.
_READINESS_SUBPROCESS_CASE_TIMEOUT_S = 30


def _clean_probe_env() -> dict[str, str]:
    """Copy os.environ for independent top-level probes without inherited Python/hop env."""
    return _isolated_subprocess_env()


def effective_budget_s(check: Check) -> float:
    """The worst-case wall time an outer caller must budget for one check attempt."""
    return check.budget_s if check.budget_s is not None else float(check.timeout_s)


def total_timeout_budget_s(checks: list[Check]) -> float:
    """Sum each check's effective budget across its bounded timeout retries."""
    total = 0.0
    for check in checks:
        attempts = 1 + min(max(0, check.retry_on_timeout), _MAX_TIMEOUT_RETRIES)
        total += effective_budget_s(check) * attempts
    return total


def _search_flag_sweep_case_count() -> int:
    # +1 for the `tg search --help` read the validator issues before the sweep itself.
    return len(_public_search_flag_sweep_cases(Path("."))) + 1


def _search_flag_sweep_budget_s() -> float:
    return _search_flag_sweep_case_count() * _READINESS_SUBPROCESS_CASE_TIMEOUT_S


def _windows_launcher_quoted_budget_s() -> float:
    return len(_WINDOWS_LAUNCHER_QUOTED_CASE_LABELS) * _READINESS_SUBPROCESS_CASE_TIMEOUT_S


_PYTHON_SUBPROCESS_TG_VERSION_PROBE = (
    "import os, subprocess, sys; "
    "env = {k: v for k, v in os.environ.items() "
    "if k.upper() not in {'PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV', '__PYVENV_LAUNCHER__'}}; "
    "completed = subprocess.run(['tg', '--version'], capture_output=True, text=True, env=env); "
    "sys.stdout.write(completed.stdout); "
    "sys.stderr.write(completed.stderr); "
    "raise SystemExit(completed.returncode)"
)


def read_project_version(repo_root: Path) -> str:
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _json_from_stdout(stdout: str) -> Any:
    stripped = stdout.strip()
    if not stripped:
        raise ReadinessError("expected JSON output, got empty stdout")
    starts = [idx for idx in (stripped.find("{"), stripped.find("[")) if idx >= 0]
    if not starts:
        raise ReadinessError("expected JSON output, found no JSON object or array")
    decoder = json.JSONDecoder()
    payload, _offset = decoder.raw_decode(stripped[min(starts) :])
    return payload


def _norm_path(value: object) -> str:
    if value is None:
        return ""
    return str(value).replace("\\", "/").rstrip("/").lower()


def validate_version_output(stdout: str, _repo_root: Path, expected_version: str) -> None:
    expected_lines = {f"tensor-grep {expected_version}", f"tg {expected_version}"}
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not expected_lines.intersection(lines):
        raise ReadinessError(
            f"expected one of {sorted(expected_lines)!r} in version output, got {lines or ['<empty>']}"
        )


def validate_repo_cli_warmup_version_output(
    stdout: str, repo_root: Path, expected_version: str
) -> None:
    try:
        validate_version_output(stdout, repo_root, expected_version)
    except ReadinessError as exc:
        raise ReadinessError(
            f"repo-local uv/tg entrypoint is stale or unsynchronized: {exc}. "
            "Run `uv sync` or `uv run --refresh-package tensor-grep tg --version` "
            "before trusting repo-local dogfood. Run checkout scripts with the selected "
            "checkout's .venv interpreter after refreshing; the harness interpreter may "
            "otherwise import unrelated or stale package metadata."
        ) from exc


_WINDOWS_LAUNCHER_QUOTED_CASE_LABELS = (
    "cmd /c tg via Python subprocess.run([...])",
    "direct tg.cmd via Python subprocess.run([...])",
)


def validate_windows_launcher_quoted_patterns(
    _stdout: str, repo_root: Path, _expected_version: str
) -> None:
    if not IS_WINDOWS:
        return

    probe_dir = repo_root / "artifacts" / "agent_readiness"
    probe_dir.mkdir(parents=True, exist_ok=True)
    probe_file = probe_dir / "launcher_argv_probe.txt"
    probe_file.write_text("agent launcher sentinel\nplain text\n", encoding="utf-8")

    pattern = "agent no-such-phrase"
    tg_cmd = shutil.which("tg.cmd")
    if not tg_cmd:
        raise ReadinessError("could not resolve public tg.cmd for quoted-argument probe")

    cmd_case, direct_case = _WINDOWS_LAUNCHER_QUOTED_CASE_LABELS
    cases = [
        (cmd_case, ["cmd", "/c", "tg", "search", pattern, str(probe_file)]),
        (direct_case, [tg_cmd, "search", pattern, str(probe_file)]),
    ]
    for label, command in cases:
        completed = subprocess.run(
            command,
            cwd=repo_root,
            env=_clean_probe_env(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=_READINESS_SUBPROCESS_CASE_TIMEOUT_S,
            check=False,
        )
        stdout = completed.stdout.strip()
        stderr = completed.stderr.strip()
        if completed.returncode != 1 or stdout or "no-such-phrase" in stderr:
            raise ReadinessError(
                f"{label} did not preserve quoted multi-word no-match pattern; "
                f"exit={completed.returncode}, stdout={stdout or '<empty>'}, "
                f"stderr={stderr or '<empty>'}"
            )


def _public_search_flag_sweep_cases(
    probe_dir: Path, *, native_tg_binary: Path | None = None
) -> list[tuple[str, list[str]]]:
    root_command = str(native_tg_binary) if native_tg_binary is not None else "tg"
    log_file = probe_dir / "app.log"
    inverse_config_flags = [
        "--no-pcre2-unicode",
        "--no-auto-hybrid-regex",
        "--no-text",
        "--no-binary",
        "--no-follow",
        "--no-glob-case-insensitive",
        "--no-ignore-file-case-insensitive",
        "--ignore-dot",
        "--ignore-exclude",
        "--ignore-files",
        "--ignore-global",
        "--ignore-messages",
        "--ignore-parent",
        "--ignore-vcs",
        "--no-one-file-system",
        "--no-block-buffered",
        "--no-byte-offset",
        "--no-column",
        "--no-crlf",
        "--no-encoding",
        "--no-fixed-strings",
        "--no-invert-match",
        "--no-mmap",
        "--no-multiline",
        "--no-multiline-dotall",
        "--no-pcre2",
        "--no-pre",
        "--no-search-zip",
        "--no-context-separator",
        "--no-include-zero",
        "--no-line-buffered",
        "--no-max-columns-preview",
        "--no-trim",
        "--no-json",
        "--no-stats",
    ]
    return [
        ("short-with-filename", ["tg", "search", "-H", "ERROR", str(log_file)]),
        (
            "long-with-filename",
            ["tg", "search", "--with-filename", "ERROR", str(log_file)],
        ),
        ("short-no-filename", ["tg", "search", "-I", "ERROR", str(log_file)]),
        (
            "long-no-filename",
            ["tg", "search", "--no-filename", "ERROR", str(log_file)],
        ),
        ("short-quiet", ["tg", "search", "-q", "ERROR", str(log_file)]),
        ("long-quiet", ["tg", "search", "--quiet", "ERROR", str(log_file)]),
        ("short-no-line-number", ["tg", "search", "-N", "ERROR", str(log_file)]),
        (
            "long-no-line-number",
            ["tg", "search", "--no-line-number", "ERROR", str(log_file)],
        ),
        ("stats", ["tg", "search", "--stats", "ERROR", str(log_file)]),
        ("debug", ["tg", "search", "--debug", "ERROR", str(log_file)]),
        ("trace", ["tg", "search", "--trace", "ERROR", str(log_file)]),
        ("pcre2-unicode", ["tg", "search", "--pcre2-unicode", "ERROR", str(log_file)]),
        (
            "rg-inverse-config-overrides",
            ["tg", "search", *inverse_config_flags, "ERROR", str(log_file)],
        ),
        (
            "column-no-column-last-wins",
            [
                "tg",
                "search",
                "--format",
                "rg",
                "--column",
                "--no-column",
                "-n",
                "-F",
                "ERROR",
                str(log_file),
            ],
        ),
        ("ignore", ["tg", "search", "--ignore", "ERROR", str(log_file)]),
        ("messages", ["tg", "search", "--messages", "ERROR", str(log_file)]),
        ("require-git", ["tg", "search", "--require-git", "ERROR", str(log_file)]),
        ("no-hidden", ["tg", "search", "--no-hidden", "ERROR", str(log_file)]),
        ("engine", ["tg", "search", "--engine", "auto", "ERROR", str(log_file)]),
        ("case-sensitive", ["tg", "search", "-s", "ERROR", str(log_file)]),
        ("line-regexp", ["tg", "search", "-x", "ERROR failed", str(log_file)]),
        ("threads", ["tg", "search", "-j", "1", "ERROR", str(log_file)]),
        ("iglob", ["tg", "search", "--iglob", "*.log", "ERROR", str(probe_dir)]),
        ("type-not", ["tg", "search", "-T", "rust", "ERROR", str(probe_dir)]),
        ("unrestricted", ["tg", "search", "-u", "ERROR", str(probe_dir)]),
        (
            "root-option-first-sort",
            [root_command, "--sort", "path", "-n", "-F", "ERROR", str(probe_dir)],
        ),
        ("root-option-first-type", [root_command, "-t", "rust", "fn", str(probe_dir)]),
        (
            "root-option-first-count-matches",
            [root_command, "--count-matches", "ERROR", str(log_file)],
        ),
        # C1/C2/C3 (2026-09-12): the native root door historically refused these rg-style
        # spellings in root (option-first) position while the explicit `search` form accepted
        # them ("error: unexpected argument '--glob' found" on shipped tg 1.119.4). Each case
        # below must exit 0/1 (or a disclosed-incomplete 2) with NO "unexpected argument"
        # stderr -- the sweep fails while the root door is broken, so the gate cannot stay
        # green over the defect. Attached short-value forms (-tpy/-C2/-g*.py) cover the
        # matcher half (C2).
        (
            "root-option-first-glob",
            [root_command, "ERROR", "--glob", "*.log", str(probe_dir)],
        ),
        (
            "root-option-first-glob-short",
            [root_command, "ERROR", "-g", "*.log", str(probe_dir)],
        ),
        (
            "root-option-first-glob-attached",
            [root_command, "ERROR", "-g*.log", str(probe_dir)],
        ),
        ("root-option-first-type-attached", [root_command, "ERROR", "-tpy", str(probe_dir)]),
        ("root-option-first-files", [root_command, "--files", str(probe_dir)]),
        (
            "root-option-first-files-with-matches",
            [root_command, "-l", "ERROR", str(log_file)],
        ),
        (
            "root-option-first-files-with-matches-long",
            [root_command, "--files-with-matches", "ERROR", str(log_file)],
        ),
        ("root-option-first-multiline", [root_command, "-U", "ERROR", str(log_file)]),
        ("root-option-first-multiline-long", [root_command, "--multiline", "ERROR", str(log_file)]),
        ("root-option-first-hidden", [root_command, "--hidden", "ERROR", str(probe_dir)]),
        ("root-option-first-null", [root_command, "-0", "ERROR", str(log_file)]),
        ("root-option-first-null-long", [root_command, "--null", "ERROR", str(log_file)]),
        ("root-option-first-max-depth", [root_command, "-d", "2", "ERROR", str(probe_dir)]),
        (
            "root-option-first-max-depth-long",
            [root_command, "--max-depth", "2", "ERROR", str(probe_dir)],
        ),
        ("root-option-first-smart-case", [root_command, "-S", "ERROR", str(log_file)]),
        (
            "root-option-first-smart-case-long",
            [root_command, "--smart-case", "ERROR", str(log_file)],
        ),
        (
            "root-option-first-context-attached",
            [root_command, "ERROR", "-C2", str(log_file)],
        ),
    ]


def _extract_help_option_tokens(help_text: str) -> set[str]:
    return set(re.findall(r"(?<![\w-])-{1,2}[A-Za-z0-9][A-Za-z0-9_.-]*", help_text))


def _search_flag_tokens_for_sweep(command: list[str]) -> set[str]:
    tokens: set[str] = set()
    for arg in command[1:]:
        if arg == "--":
            break
        if re.fullmatch(r"-[A-Za-z0-9.]", arg) or re.fullmatch(
            r"--[A-Za-z0-9][A-Za-z0-9_.-]*", arg
        ):
            tokens.add(arg)
    return tokens


# Task #276 slice C0 -- make exit-code consumers three-state aware BEFORE the native
# search path starts exiting 2 on an incomplete walk.
#
# The contract the producer will emit: 0/1 = parse output; 2 = parse output AND read the
# incompleteness marker; >2 = error.
#
# This is deliberately an ALLOW-LIST, not "tolerate exit 2". Exit 2 is ALSO the code for a
# catastrophic failure -- a regex syntax error, an unresolvable engine -- exactly as it is in
# ripgrep, whose own docs call 2 "true for both catastrophic errors ... and soft errors". A
# blanket `returncode == 2 -> continue` would swallow every one of those and turn this sweep
# into a check that cannot fail, which is the failure mode this repo names Form 1.
#
# So: tolerate 2 ONLY when the run explained itself. The marker must be PRESENT. No marker,
# no tolerance.
#
# HONEST DIFFERENCE from the #121 carve-out below: that one is scoped to a single label AND
# a precondition (rg absent) AND a stderr substring. This guard has only the substring --
# it applies to all 28 labels with no precondition. That is a deliberately wider allow-list,
# so the marker set is the ONLY thing keeping it honest; widen that set with care.
# The JSON envelope's keys (json_fmt.py:127, :140) AND the plain-text route's stderr sentinel.
# BOTH are required, and an independent audit caught why: every one of the 28 sweep cases is
# plain-text (`--no-json` is even in the inverse-flag set), and NO tg route writes either JSON key
# to stderr -- so a JSON-key-only check has a treatment arm that can never fire on the routes this
# consumer actually runs. The plain-text disclosure is `tg: rg exited 2, keeping partial results:
# {reason}` (ripgrep_backend.py:143, :324, :443, and the timeout variant at :187), so the sentinel
# below is the phrase that route really emits.
_INCOMPLETENESS_MARKERS = (
    "result_incomplete",
    "incomplete_reason_class",
    "keeping partial results",
)


def _disclosed_incomplete(stdout: str, stderr: str) -> bool:
    """True when an exit-2 run disclosed that its scan was incomplete.

    Reads both streams because the marker's home differs by route: the `--json` envelope
    carries the KEYS in stdout, while the plain-text route emits its own stderr sentinel
    (`keeping partial results`). Merely naming a path on stderr is NOT a disclosure -- a
    permission-denied line with no sentinel is indistinguishable from a hard failure.

    CALL-SITE ASSUMPTION -- read this before reusing the helper elsewhere. The substring test is
    safe HERE because the sweep searches a corpus this script authors itself and passes by
    explicit path (`_public_search_flag_sweep_cases` builds `probe_dir/app.log` and searches it
    for "ERROR"), so no matched line can contain these tokens. It is safe on the `--json` route
    for a second, independent reason: `json_fmt.py:126` and `:139` emit both keys ONLY when the
    result is actually incomplete, so a complete envelope never carries the strings either.

    Both of those are properties of the CALLER, not of this function. A sweep case that searched
    the repository itself would break the first one immediately -- `json_fmt.py` contains the
    literal "result_incomplete" -- and a failed run whose output happened to include such a line
    would then read as disclosed. If you add a case that searches real source, switch this to a
    structured check (parse stdout as JSON, test for the KEY) instead of widening the corpus.
    """
    haystack = f"{stdout} {stderr}"
    return any(marker in haystack for marker in _INCOMPLETENESS_MARKERS)


def _ripgrep_available() -> bool:
    """Whether tg can resolve a ripgrep binary (TG_RG_PATH / PATH / bundled). Gates the
    #121 tolerance in the flag sweep below: `--count-matches` needs rg for its per-occurrence
    count, so both tg front doors refuse cleanly (structured exit 2) when rg is unresolvable
    instead of emitting a silently-wrong line count."""
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    return bool(RipgrepBackend().is_available())


def validate_public_search_advertised_flag_sweep(
    _stdout: str, repo_root: Path, _expected_version: str
) -> None:
    if shutil.which("tg") is None:
        raise ReadinessError("could not resolve public tg command for search flag sweep")
    try:
        native_tg_binary = resolve_native_tg_binary()
    except FileNotFoundError as exc:
        raise ReadinessError(
            f"could not resolve native tg binary for root-option-first search flag sweep: {exc}"
        ) from exc
    if native_tg_binary is None:
        raise ReadinessSkip(
            "native root-option-first search flag sweep skipped: "
            "resolve_native_tg_binary() found no compatible native tg binary "
            "(set TG_NATIVE_TG_BINARY to run this gate)"
        )

    rg_available = _ripgrep_available()
    probe_dir = repo_root / "artifacts" / "agent_readiness" / "public_search_flags"
    probe_dir.mkdir(parents=True, exist_ok=True)
    (probe_dir / "app.log").write_text("ERROR failed\nINFO ok\n", encoding="utf-8")
    (probe_dir / "lib.rs").write_text("fn main() {}\n", encoding="utf-8")

    help_result = subprocess.run(
        ["tg", "search", "--help"],
        cwd=repo_root,
        env=_clean_probe_env(),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=_READINESS_SUBPROCESS_CASE_TIMEOUT_S,
        check=False,
    )
    if help_result.returncode != 0:
        raise ReadinessError(
            "could not read public tg search --help for advertised flag sweep: "
            f"exit={help_result.returncode}, stderr={help_result.stderr.strip() or '<empty>'}"
        )
    advertised_flags = _extract_help_option_tokens(help_result.stdout)
    required_flags = set().union(
        *(
            _search_flag_tokens_for_sweep(command)
            for _label, command in _public_search_flag_sweep_cases(
                probe_dir, native_tg_binary=native_tg_binary
            )
        )
    )
    missing_flags = sorted(required_flags - advertised_flags)
    if missing_flags:
        raise ReadinessError(
            "search help missing advertised sweep flags: " + ", ".join(missing_flags)
        )

    failures: list[str] = []
    for label, command in _public_search_flag_sweep_cases(
        probe_dir, native_tg_binary=native_tg_binary
    ):
        completed = subprocess.run(
            command,
            cwd=repo_root,
            env=_clean_probe_env(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=_READINESS_SUBPROCESS_CASE_TIMEOUT_S,
            check=False,
        )
        stderr = completed.stderr.strip()
        stdout = completed.stdout.strip()
        # task #121: `--count-matches` needs rg for its per-occurrence count; both tg front
        # doors refuse cleanly (structured exit 2) when rg is unresolvable rather than emit a
        # silently-wrong line count. Accept that refuse here instead of flagging it as a sweep
        # failure -- but ONLY when rg is genuinely absent (when rg IS available the probe must
        # still exit 0/1 as before, so a real regression that breaks the flag still fails).
        if (
            label == "root-option-first-count-matches"
            and not rg_available
            and completed.returncode == 2
            and "count-matches" in stderr.lower()
        ):
            continue
        # Task #276 slice C0: an incomplete-but-honest scan exits 2 and says so. Accept that
        # ONLY with the marker present -- see `_disclosed_incomplete` for why this is an
        # allow-list rather than a bare `== 2` tolerance.
        if completed.returncode == 2 and _disclosed_incomplete(stdout, stderr):
            continue
        if completed.returncode not in {0, 1}:
            failures.append(
                f"{label}: exit={completed.returncode}, command={command!r}, "
                f"stdout={stdout or '<empty>'}, stderr={stderr or '<empty>'}"
            )
            continue
        if "unexpected argument" in stderr.lower():
            failures.append(
                f"{label}: command={command!r} emitted unexpected-argument stderr: {stderr}"
            )

    if failures:
        raise ReadinessError("public search advertised flag sweep failed: " + "; ".join(failures))


def _validate_doctor_payload(
    stdout: str,
    _repo_root: Path,
    expected_version: str,
    *,
    require_fresh_shell_match: bool,
    require_route_diagnostics: bool = True,
    require_native_version_contract: bool = True,
) -> None:
    payload = _json_from_stdout(stdout)
    if not isinstance(payload, dict):
        raise ReadinessError("doctor JSON must be an object")
    if payload.get("version") != expected_version:
        raise ReadinessError(
            f"doctor version mismatch: expected {expected_version}, got {payload.get('version')}"
        )
    first_matches = payload.get("path_tg_first_version_matches")
    if first_matches is False:
        message = "doctor reports PATH first tg version does not match"
        if warning := payload.get("path_tg_foreign_warning"):
            message = f"{message}: {warning}"
        if remediation := payload.get("path_tg_foreign_remediation"):
            message = f"{message} Remediation: {remediation}"
        raise ReadinessError(message)
    backend = payload.get("search_acceleration_backend")
    if backend not in {
        "rust-core-extension",
        "native-standalone",
        "standalone-native-tg",
        "python",
    }:
        raise ReadinessError(f"unexpected search acceleration backend: {backend!r}")
    launcher_kind = payload.get("path_tg_first_launcher_kind")
    if require_route_diagnostics and not isinstance(launcher_kind, str):
        raise ReadinessError("doctor JSON missing launcher route diagnostics")
    fresh_candidates = payload.get("fresh_shell_path_tg_candidates")
    fresh_shell_unprobed = isinstance(fresh_candidates, list) and len(fresh_candidates) == 0
    fresh_launcher_kind = payload.get("fresh_shell_path_tg_first_launcher_kind")
    if require_route_diagnostics and not fresh_shell_unprobed:
        if not isinstance(fresh_launcher_kind, str):
            raise ReadinessError("doctor JSON missing launcher route diagnostics")
    if isinstance(fresh_launcher_kind, str):
        fresh_matches = payload.get("fresh_shell_path_tg_first_version_matches")
        if fresh_matches is not True:
            message = "doctor reports fresh-shell tg version does not match"
            if warning := payload.get("fresh_shell_path_tg_foreign_warning"):
                message = f"{message}: {warning}"
            if remediation := payload.get("fresh_shell_path_tg_foreign_remediation"):
                message = f"{message} Remediation: {remediation}"
            fresh_is_foreign = payload.get("fresh_shell_path_tg_first_is_foreign") is True
            if require_fresh_shell_match or fresh_is_foreign:
                raise ReadinessError(message)
    if IS_WINDOWS and require_route_diagnostics:
        python_launcher_kind = payload.get("python_subprocess_path_tg_first_launcher_kind")
        if not isinstance(python_launcher_kind, str):
            raise ReadinessError("doctor JSON missing Python subprocess launcher route diagnostics")
        python_matches = payload.get("python_subprocess_path_tg_first_version_matches")
        if python_matches is not True:
            message = "doctor reports Python subprocess tg version does not match"
            if warning := payload.get("python_subprocess_path_tg_foreign_warning"):
                message = f"{message}: {warning}"
            if remediation := payload.get("python_subprocess_path_tg_foreign_remediation"):
                message = f"{message} Remediation: {remediation}"
            raise ReadinessError(message)
    rust_matches = payload.get("rust_binary_version_matches")
    rust_status = payload.get("rust_binary_version_status")
    rust_version_ok = rust_status == "matches" and rust_matches is True
    stale_skip_ok = rust_status == "stale-skipped" and rust_matches is None
    missing_repo_native_ok = (
        not require_native_version_contract
        and rust_status == "missing"
        and rust_matches is None
        and backend == "rust-core-extension"
    )
    if not (rust_version_ok or stale_skip_ok or missing_repo_native_ok):
        raise ReadinessError(
            "doctor reports managed native-upgrade contract drift: "
            f"rust_binary_version_matches={rust_matches!r}, "
            f"rust_binary_version_status={rust_status!r}"
        )


def validate_doctor_payload(stdout: str, repo_root: Path, expected_version: str) -> None:
    _validate_doctor_payload(
        stdout,
        repo_root,
        expected_version,
        require_fresh_shell_match=True,
    )


def validate_public_doctor_payload(stdout: str, repo_root: Path, expected_version: str) -> None:
    _validate_doctor_payload(
        stdout,
        repo_root,
        expected_version,
        require_fresh_shell_match=False,
        require_route_diagnostics=False,
        require_native_version_contract=False,
    )


def validate_repo_doctor_payload(stdout: str, repo_root: Path, expected_version: str) -> None:
    _validate_doctor_payload(
        stdout,
        repo_root,
        expected_version,
        require_fresh_shell_match=False,
        require_native_version_contract=False,
    )


def validate_context_render_payload(
    stdout: str, _repo_root: Path | None = None, *, expected_fragment: str
) -> None:
    payload = _json_from_stdout(stdout)
    if not isinstance(payload, dict):
        raise ReadinessError("context-render JSON must be an object")

    primary_file = _norm_path((payload.get("edit_plan_seed") or {}).get("primary_file"))
    if not primary_file:
        raise ReadinessError("context-render missing edit_plan_seed.primary_file")

    consistency = payload.get("context_consistency")
    if not isinstance(consistency, dict):
        raise ReadinessError("context-render missing context_consistency object")

    selected_files = {
        _norm_path(item.get("path")) for item in payload.get("files", []) if isinstance(item, dict)
    }
    selected_sources = {
        _norm_path(item.get("file") or item.get("path"))
        for item in payload.get("sources", [])
        if isinstance(item, dict)
    }
    follow_ups = {
        _norm_path(item.get("path") or item.get("file"))
        for item in (payload.get("navigation_pack") or {}).get("follow_up_reads", [])
        if isinstance(item, dict)
    }
    represented_paths = selected_files | selected_sources | follow_ups
    is_represented = any(
        path and (path == primary_file or path.endswith(primary_file)) for path in represented_paths
    )
    omitted_primary = consistency.get("omitted_primary_file")
    if not is_represented and not omitted_primary:
        raise ReadinessError(
            "edit_plan_seed.primary_file is not represented and no omission reason was emitted"
        )

    nav_file = _norm_path(
        ((payload.get("navigation_pack") or {}).get("primary_target") or {}).get("file")
    )
    if (
        nav_file
        and primary_file
        and nav_file != primary_file
        and not nav_file.endswith(primary_file)
    ):
        raise ReadinessError(
            "navigation_pack.primary_target contradicts edit_plan_seed.primary_file"
        )

    rendered_context = str(payload.get("rendered_context") or "")
    rendered_sources = "\n".join(
        str(item.get("rendered_source") or "")
        for item in payload.get("sources", [])
        if isinstance(item, dict)
    )
    if expected_fragment not in rendered_context and expected_fragment not in rendered_sources:
        raise ReadinessError(f"missing expected context fragment: {expected_fragment}")


def _validate_invoice_context(stdout: str, repo_root: Path, _expected_version: str) -> None:
    validate_context_render_payload(
        stdout, repo_root, expected_fragment="tax = subtotal * TAX_RATE"
    )


def validate_ast_info(stdout: str, _repo_root: Path, _expected_version: str) -> None:
    payload = _json_from_stdout(stdout)
    languages: object
    if isinstance(payload, dict):
        languages = payload.get("languages")
    else:
        languages = payload
    if not isinstance(languages, list) or "python" not in {str(item) for item in languages}:
        raise ReadinessError("ast-info JSON must expose the python language identifier")


def validate_ast_run(stdout: str, _repo_root: Path, _expected_version: str) -> None:
    payload = _json_from_stdout(stdout)
    text = json.dumps(payload, sort_keys=True)
    if "calculateTotal" not in text:
        raise ReadinessError("AST run smoke did not emit the expected JavaScript call match")


def validate_docs_claims(_stdout: str, repo_root: Path, expected_version: str) -> None:
    required_docs = [
        repo_root / "AGENTS.md",
        repo_root / "README.md",
        repo_root / "SKILL.md",
        repo_root / "docs" / "CONTRACTS.md",
    ]
    required_fragments = [
        f"v{expected_version}",
        "python scripts/agent_readiness.py",
        "context_consistency",
        "tg agent",
        "agent-capsule-hardcases",
        "validated compatibility set",
        "broad generated-root scan",
        "rg` remains",
        "ast-grep",
    ]
    missing: list[str] = []
    current_version_pattern = re.compile(
        r"current `v(?P<version>\d+\.\d+\.\d+)` "
        r"(?P<subject>shell/version resolution|positioning|release line)"
    )
    latest_release_patterns = [
        (
            "latest tagged GitHub release",
            re.compile(
                r"Latest tagged GitHub release:\s*\[`v(?P<version>\d+\.\d+\.\d+)`\]",
                re.IGNORECASE,
            ),
        ),
        (
            "latest complete PyPI release",
            re.compile(
                r"Latest complete PyPI release:\s*\[`v(?P<version>\d+\.\d+\.\d+)`\]",
                re.IGNORECASE,
            ),
        ),
    ]

    def allows_complete_public_release_lag(content: str, found_version: str) -> bool:
        publication_failed = (
            "asset/PyPI publication did not complete" in content
            or "`publish-pypi` did not complete" in content
        )
        return (
            publication_failed
            and "`publish-success-gate` failed" in content
            and f"PyPI latest remains `{found_version}`" in content
        )

    for path in required_docs:
        content = path.read_text(encoding="utf-8")
        # README is the marketing-facing doc â€” exempt it from the technical-fragment pins (those
        # claims are governed in the dedicated docs above), but still enforce version-staleness below.
        if path.name != "README.md":
            for fragment in required_fragments:
                if fragment not in content:
                    missing.append(f"{path.relative_to(repo_root)} missing `{fragment}`")
        for match in current_version_pattern.finditer(content):
            found = match.group("version")
            if found != expected_version:
                missing.append(
                    f"{path.relative_to(repo_root)} contains stale current release prose "
                    f"`v{found}` for {match.group('subject')}; expected `v{expected_version}`"
                )
        for subject, pattern in latest_release_patterns:
            for match in pattern.finditer(content):
                found = match.group("version")
                if found != expected_version:
                    if (
                        subject == "latest complete PyPI release"
                        and allows_complete_public_release_lag(content, found)
                    ):
                        continue
                    missing.append(
                        f"{path.relative_to(repo_root)} contains stale {subject} "
                        f"`v{found}`; expected `v{expected_version}`"
                    )

    gpu_docs = [
        # README.md excluded (marketing doc); the GPU claims are governed in benchmarks and gpu_crossover.
        repo_root / "docs" / "benchmarks.md",
        repo_root / "docs" / "gpu_crossover.md",
    ]
    gpu_fragments = [
        "native_gpu",
        "sidecar",
        "public_managed_promotion_ready",
        "not_gpu_proof_reason",
    ]
    banned_gpu_fragments = [
        "mathematically guaranteeing",
        "0ms interpreter lag",
        "peak theoretical throughput",
        "further buries",
        "designed to win on larger files",
        "GPU-ready",
    ]
    for path in gpu_docs:
        content = path.read_text(encoding="utf-8")
        lower_content = content.lower()
        for fragment in gpu_fragments:
            haystack = lower_content if fragment == "no crossover" else content
            needle = fragment if fragment != "no crossover" else fragment.lower()
            if needle not in haystack:
                missing.append(f"{path.relative_to(repo_root)} missing `{fragment}`")
        for fragment in banned_gpu_fragments:
            if fragment in content:
                missing.append(f"{path.relative_to(repo_root)} contains `{fragment}`")

    for path in (repo_root / "docs" / "benchmarks.md", repo_root / "docs" / "gpu_crossover.md"):
        content = path.read_text(encoding="utf-8")
        for fragment in (
            "rg -F -e ... -e ...",
            "native CUDA",
        ):
            if fragment not in content:
                missing.append(f"{path.relative_to(repo_root)} missing `{fragment}`")
    if missing:
        raise ReadinessError("; ".join(missing))


def validate_state_and_lsp_integrity(_stdout: str, repo_root: Path, _expected_version: str) -> None:
    try:
        run_state_and_lsp_integrity_checks(repo_root, env=_clean_probe_env())
    except StateLspReadinessSkip as exc:
        raise ReadinessSkip(str(exc)) from exc
    except StateLspReadinessError as exc:
        raise ReadinessError(str(exc)) from exc


def build_check_plan(
    *,
    repo_root: Path,
    expected_version: str,
    include_shell_probes: bool,
    include_wsl_probe: bool,
    only_shell_probes: bool = False,
) -> list[Check]:
    checks: list[Check] = []
    if include_shell_probes:
        powershell_probe = (
            ["powershell", "-NoProfile", "-Command", "tg --version"]
            if IS_WINDOWS
            else ["tg", "--version"]
        )
        # A101 (2026-08-13): public-version-powershell flaked 3x in 3 windows-agent-readiness
        # runs at timeout_s=30 while the pwsh -NoProfile sibling passed in <1s -- Windows
        # PowerShell 5.1 cold start on a fresh runner is the leading hypothesis, but the fix
        # is deliberately mechanism-independent: raise the budget AND allow one bounded
        # timeout retry. The third sighting is a structural-fix signal, not a rerun signal.
        checks.extend([
            Check(
                name="public-version-powershell",
                command=powershell_probe,
                description="Verify profiled shell public tg version.",
                timeout_s=90,
                retry_on_timeout=1,
                validator=validate_version_output,
            ),
            Check(
                name="public-version-cmd",
                command=["cmd", "/c", "tg --version"],
                description="Verify cmd.exe public tg version.",
                timeout_s=90,
                retry_on_timeout=1,
                validator=validate_version_output,
                required=False,
            ),
            Check(
                name="public-version-pwsh-noprofile",
                command=["pwsh", "-NoProfile", "-Command", "tg --version"],
                description="Verify unprofiled PowerShell public tg version.",
                timeout_s=90,
                retry_on_timeout=1,
                validator=validate_version_output,
                required=False,
            ),
            Check(
                name="public-version-git-bash",
                command=["bash", "-lc", "command -v tg && tg --version"],
                description="Verify Git Bash/no-extension shim public tg version.",
                timeout_s=90,
                retry_on_timeout=1,
                validator=validate_version_output,
                required=False,
                skip_error_patterns=(
                    "Windows Subsystem for Linux has no installed distributions",
                    "Use 'wsl.exe --list --online'",
                ),
            ),
        ])
        if include_wsl_probe:
            checks.append(
                Check(
                    name="public-version-wsl",
                    command=["wsl", "bash", "-lc", "command -v tg && tg --version"],
                    description="Verify WSL public tg shim version.",
                    timeout_s=30,
                    validator=validate_version_output,
                    required=False,
                )
            )
        if IS_WINDOWS:
            checks.extend([
                Check(
                    name="public-version-python-subprocess",
                    command=[
                        sys.executable,
                        "-c",
                        _PYTHON_SUBPROCESS_TG_VERSION_PROBE,
                    ],
                    description=("Verify Python subprocess(['tg', ...]) resolves tensor-grep."),
                    timeout_s=30,
                    validator=validate_version_output,
                ),
                Check(
                    name="public-doctor-cmd",
                    command=["cmd", "/c", "tg doctor --json --no-lsp"],
                    description="Verify cmd.exe public tg can run sidecar-backed doctor.",
                    timeout_s=90,
                    validator=validate_public_doctor_payload,
                ),
                Check(
                    name="public-doctor-pwsh-noprofile",
                    command=[
                        "pwsh",
                        "-NoProfile",
                        "-Command",
                        "tg doctor --json --no-lsp",
                    ],
                    description=(
                        "Verify unprofiled PowerShell public tg can run sidecar-backed doctor."
                    ),
                    timeout_s=90,
                    validator=validate_public_doctor_payload,
                    required=False,
                ),
                Check(
                    name="public-windows-launcher-quoted-patterns",
                    command=[],
                    description=(
                        "Verify cmd.exe and direct tg.cmd preserve quoted multi-word "
                        "no-match patterns."
                    ),
                    timeout_s=30,
                    validator=validate_windows_launcher_quoted_patterns,
                    budget_s=_windows_launcher_quoted_budget_s(),
                ),
            ])
        checks.append(
            Check(
                name="public-search-advertised-flag-sweep",
                command=[],
                description=(
                    "Verify installed public tg accepts advertised rg-style search flags "
                    "and option-first root search forwarding."
                ),
                timeout_s=60,
                validator=validate_public_search_advertised_flag_sweep,
                budget_s=_search_flag_sweep_budget_s(),
            )
        )

    if only_shell_probes:
        return checks

    checks.extend([
        Check(
            name="repo-cli-build-warmup",
            command=["uv", "run", "--no-sync", "tg", "--version"],
            description=(
                "Warm and verify the prepared repo-local uv/tg entrypoint without syncing or rebuilding."
            ),
            timeout_s=240 if IS_WINDOWS else 180,
            validator=validate_repo_cli_warmup_version_output,
        ),
        Check(
            name="repo-doctor",
            command=["uv", "run", "--no-sync", "tg", "doctor", "--json", "--no-lsp"],
            description="Verify repo tg doctor reports version and PATH parity.",
            timeout_s=90,
            validator=validate_repo_doctor_payload,
        ),
        Check(
            name="context-render-trust",
            command=[
                "uv",
                "run",
                "--no-sync",
                "tg",
                "context-render",
                "tests/unit/test_trust_planning.py",
                "invoice tax calculation",
                "--json",
            ],
            description="Verify context-render keeps primary target and body context useful.",
            timeout_s=90,
            validator=_validate_invoice_context,
        ),
        Check(
            name="rg-parity-edges",
            command=[
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "tests/e2e/test_rg_parity_edges.py",
                "-q",
            ],
            description="Verify deterministic rg parity edge cases.",
            timeout_s=180,
        ),
        Check(
            name="broad-generated-scan-guard",
            command=[
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "tests/unit/test_cli_modes_search_guards.py",
                "tests/unit/test_cli_bootstrap.py",
                "-q",
                "-k",
                (
                    "broad_generated_root_scan or normal_search_refuses_broad_generated_root "
                    "or unbounded_generated_root_search or unbounded_workspace_root_search"
                ),
            ],
            description=(
                "Verify broad generated-root file-list and normal searches require bounds or opt-in."
            ),
            timeout_s=120,
        ),
        Check(
            name="ast-info-json",
            command=["uv", "run", "--no-sync", "tg", "ast-info", "--json"],
            description="Verify AST language inventory JSON is parseable.",
            timeout_s=60,
            validator=validate_ast_info,
        ),
        Check(
            name="ast-run-smoke",
            command=[
                "uv",
                "run",
                "--no-sync",
                "tg",
                "run",
                "--pattern",
                "calculateTotal",
                "tests/fixtures/ast_smoke",
                "--lang",
                "js",
                "--json",
            ],
            description="Verify AST run smoke through the repo CLI.",
            timeout_s=90,
            validator=validate_ast_run,
            skip_error_patterns=(
                "Explicit AST search requires AST dependencies",
                "no AST backend is available",
            ),
        ),
        Check(
            name="mcp-context-render-smoke",
            command=[
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "tests/unit/test_mcp_server_context_session.py",
                "-q",
                "-k",
                "test_tg_context_render_mcp_preserves_invoice_tax_body_and_primary_target",
            ],
            description="Verify MCP context-render preserves invoice tax body and target.",
            timeout_s=120,
        ),
        Check(
            name="mcp-stdio-protocol-smoke",
            command=[
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "tests/integration/test_mcp_stdio_protocol.py",
                "-q",
            ],
            description="Verify tg mcp stdio initialize, tools/list, and tools/call roundtrip.",
            timeout_s=240,
        ),
        Check(
            name="agent-capsule",
            command=[
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "tests/unit/test_cli_modes_agent_capsule.py",
                "tests/unit/test_cli_modes_navigation.py",
                "tests/unit/test_mcp_server_context_session.py",
                "-q",
                "-k",
                "agent_capsule",
            ],
            description="Verify tg agent Actionable Context Capsule CLI and MCP contracts.",
            timeout_s=120,
        ),
        Check(
            name="agent-capsule-mixed-language",
            command=[
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "tests/unit/test_cli_modes_agent_capsule.py",
                "tests/unit/test_cli_modes_navigation.py",
                "-q",
                "-k",
                (
                    "(agent_capsule and (language or validation or invoice)) "
                    "or context_render_filters_pytest_only_validation_for_typescript_primary "
                    "or edit_plan_filters_pytest_only_validation_for_typescript_primary"
                ),
            ],
            description="Verify mixed-language invoice capsule and validation trust stay aligned.",
            timeout_s=120,
        ),
        Check(
            name="agent-capsule-hardcases",
            command=[
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "tests/unit/test_agent_capsule_hardcases.py",
                "-q",
            ],
            description=(
                "Verify polyglot monorepo, generated-noise, and Rust/Python/JS/TS "
                "agent capsule hardcases."
            ),
            # Three live-checkout capsules can each use the 60s cold CLI deadline; reserve
            # another 60s for process startup and fixture cases on either platform.
            timeout_s=240,
        ),
        Check(
            name="state-and-lsp-integrity",
            command=[],
            description=(
                "Verify checkpoint symlink undo, fail-closed invalid ledger index handling, "
                "and native LSP references includeDeclaration over real stdio."
            ),
            timeout_s=120,
            validator=validate_state_and_lsp_integrity,
            budget_s=state_and_lsp_integrity_budget_s(),
        ),
        Check(
            name="docs-claim-check",
            command=[],
            description="Verify public docs keep the current positioning and gate command.",
            timeout_s=5,
            validator=validate_docs_claims,
        ),
    ])
    return checks


def _command_available(command: list[str]) -> bool:
    if not command:
        return True
    return shutil.which(command[0]) is not None


def _argparse_progress_interval_s(value: str) -> float:
    try:
        return positive_progress_interval_s(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _bounded_tail_lines(
    text: str,
    *,
    line_limit: int = ARTIFACT_TAIL_LINE_LIMIT,
    char_limit: int = ARTIFACT_TAIL_LINE_CHAR_LIMIT,
) -> list[str]:
    bounded: list[str] = []
    for line in text.splitlines()[-line_limit:]:
        if len(line) <= char_limit:
            bounded.append(line)
        else:
            omitted = len(line) - char_limit
            bounded.append(f"{line[:char_limit]}... <truncated {omitted} chars>")
    return bounded


def run_check(check: Check, *, repo_root: Path, expected_version: str) -> dict[str, Any]:
    started = time.monotonic()
    nested_skipped = 0
    if not _command_available(check.command):
        if check.required:
            status = "failed"
            message = f"required command not found: {check.command[0]}"
        else:
            status = "skipped"
            message = f"optional command not found: {check.command[0]}"
        return {
            "name": check.name,
            "status": status,
            "duration_s": round(time.monotonic() - started, 3),
            "command": check.command,
            "message": message,
            "attempts": 0,
        }

    stdout = ""
    stderr = ""
    returncode = 0
    attempts = 0
    max_attempts = 1 + min(max(0, check.retry_on_timeout), _MAX_TIMEOUT_RETRIES)
    try:
        if check.command:
            env = _clean_probe_env()
            last_timeout: subprocess.TimeoutExpired | None = None
            completed: subprocess.CompletedProcess[str] | None = None
            for _ in range(max_attempts):
                attempts += 1
                try:
                    completed = subprocess.run(
                        check.command,
                        cwd=repo_root,
                        env=env,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        capture_output=True,
                        timeout=check.timeout_s,
                        check=False,
                    )
                except subprocess.TimeoutExpired as exc:
                    # A101: retry a TIMEOUT only. A non-zero exit or a validator failure
                    # falls through untouched below and fails on the first attempt.
                    last_timeout = exc
                    continue
                last_timeout = None
                break
            if last_timeout is not None:
                raise last_timeout
            assert completed is not None  # max_attempts >= 1; all-timeout exits above
            stdout = completed.stdout
            stderr = completed.stderr
            returncode = completed.returncode
            if completed.returncode != 0:
                combined_output = f"{stdout}\n{stderr}"
                normalized_combined_output = combined_output.replace("\x00", "")
                for pattern in check.skip_error_patterns:
                    if pattern in combined_output or pattern in normalized_combined_output:
                        status = "skipped"
                        message = f"optional runtime unavailable: {pattern}"
                        return {
                            "name": check.name,
                            "status": status,
                            "duration_s": round(time.monotonic() - started, 3),
                            "command": check.command,
                            "returncode": returncode,
                            "message": message,
                            "stdout_tail": _bounded_tail_lines(stdout),
                            "stderr_tail": _bounded_tail_lines(stderr),
                            "attempts": attempts,
                        }
                raise ReadinessError(
                    f"exit {completed.returncode}; stderr={stderr.strip() or '<empty>'}"
                )
        if check.validator is not None:
            check.validator(stdout, repo_root, expected_version)
    except subprocess.TimeoutExpired as exc:
        status = "failed"
        message = f"timed out after {check.timeout_s}s"
        stdout = str(exc.stdout or "")
        stderr = str(exc.stderr or "")
    except ReadinessSkip as exc:
        status = "skipped"
        message = str(exc)
    except ReadinessError as exc:
        status = "failed"
        message = str(exc)
    else:
        status, nested_skipped = "passed", extract_nested_skipped_count(stdout)
        message = f"ok ({nested_skipped} skipped)" if nested_skipped > 0 else "ok"

    return {
        "name": check.name,
        "status": status,
        "duration_s": round(time.monotonic() - started, 3),
        "command": check.command,
        "returncode": returncode,
        "message": message,
        "stdout_tail": _bounded_tail_lines(stdout),
        "stderr_tail": _bounded_tail_lines(stderr),
        "attempts": attempts,
        **({"nested_skipped": nested_skipped} if status == "passed" and nested_skipped else {}),
    }


def build_report(
    *,
    results: list[dict[str, Any]],
    expected_version: str,
    repo_root: Path,
    status: str = "complete",
    current_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "artifact": "agent_readiness_report",
        "status": status,
        "expected_version": expected_version,
        "root": str(repo_root.resolve()),
        "summary": build_readiness_summary(results),
        "results": results,
    }
    if current_check is not None:
        report["current_check"] = current_check
    return report


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the fast tensor-grep agent-readiness dogfood gate."
    )
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root to validate.")
    parser.add_argument(
        "--expected-version", help="Expected tensor-grep version. Defaults to pyproject."
    )
    parser.add_argument("--output", type=Path, help="Optional JSON report path.")
    parser.add_argument("--json", action="store_true", help="Print JSON report to stdout.")
    parser.add_argument(
        "--progress",
        choices=PROGRESS_MODES,
        default="auto",
        help="Progress reporting mode: auto, always, or never. Emits to stderr only.",
    )
    parser.add_argument(
        "--progress-interval-s",
        type=_argparse_progress_interval_s,
        default=30.0,
        help="Seconds between progress heartbeats for the active phase.",
    )
    parser.add_argument(
        "--no-shell-probes", action="store_true", help="Skip public shell version probes."
    )
    parser.add_argument(
        "--only-shell-probes",
        action="store_true",
        help="Run only public shell/installation probes and skip repo-local trust checks.",
    )
    parser.add_argument("--no-wsl-probe", action="store_true", help="Skip the optional WSL probe.")
    parser.add_argument(
        "--print-timeout-budget",
        action="store_true",
        help=(
            'Print {"budget_s": <derived worst-case timeout>} for the check plan built from '
            "these SAME flags, and exit -- runs no checks."
        ),
    )
    args = parser.parse_args(argv)

    if args.no_shell_probes and args.only_shell_probes:
        parser.error("--no-shell-probes and --only-shell-probes are mutually exclusive")

    repo_root = args.root.resolve()
    expected_version = args.expected_version or read_project_version(repo_root)
    checks = build_check_plan(
        repo_root=repo_root,
        expected_version=expected_version,
        include_shell_probes=not args.no_shell_probes,
        include_wsl_probe=not args.no_wsl_probe,
        only_shell_probes=args.only_shell_probes,
    )

    if args.print_timeout_budget:
        print(json.dumps({"budget_s": total_timeout_budget_s(checks)}, sort_keys=True))
        return 0

    progress = ProgressReporter(
        mode=args.progress,
        interval_s=args.progress_interval_s,
        json_output=args.json,
    )
    results: list[dict[str, Any]] = []
    for check in checks:
        if args.output:
            _write_report(
                args.output,
                build_report(
                    results=results,
                    expected_version=expected_version,
                    repo_root=repo_root,
                    status="running",
                    current_check={"name": check.name},
                ),
            )
        with progress.phase(check.name):
            result = run_check(check, repo_root=repo_root, expected_version=expected_version)
        results.append(result)
        if not args.json:
            print(
                f"[{result['status'].upper()}] {check.name} "
                f"({result['duration_s']}s): {result['message']}"
            )

    report = build_report(results=results, expected_version=expected_version, repo_root=repo_root)
    if args.output:
        _write_report(args.output, report)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["summary"]["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
