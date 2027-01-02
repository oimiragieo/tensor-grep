import json
import logging
import os
import re
import subprocess
import sys
from collections import Counter
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from tensor_grep.backends.ast_backend import normalize_ast_language
from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.core.config import SearchConfig, validate_max_count
from tensor_grep.core.result import MatchLine, SearchResult
from tensor_grep.core.subprocess_decoding import decode_diagnostic_output, decode_protocol_output

# Per-path I/O problems ast-grep reports while still scanning the rest of the
# tree (a permission-denied system directory, a locked or vanished file, etc.).
# These are non-fatal warnings, NOT a failed run; ripgrep logs them and keeps
# going with a successful exit, and tensor-grep must do the same so one
# unreadable path cannot abort an otherwise-complete scan.
_PATH_ACCESS_WARNING_PATTERN = re.compile(
    r"access is denied"
    r"|permission denied"
    r"|os error (?:5|13)"
    r"|no such file or directory"
    r"|cannot (?:open|read|access)"
    r"|the system cannot find",
    re.IGNORECASE,
)


class _AstProjectResults(dict[str, SearchResult]):
    """Rule-keyed project results plus scan-wide metadata when no rule matched."""

    def __init__(self, aggregate: SearchResult) -> None:
        super().__init__()
        self.aggregate = aggregate


def _stderr_is_only_path_access_warnings(stderr: str) -> bool:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return False
    return all(_PATH_ACCESS_WARNING_PATTERN.search(line) for line in lines)


# The suffixes ast-grep itself reads per language (case-sensitively). A file named on its command
# line with any other suffix is skipped even under `--lang`, so it is passed on stdin instead.
_AST_GREP_SUFFIXES = {
    "python": {".py", ".py3", ".pyi", ".bzl"},
    "javascript": {".js", ".jsx", ".cjs", ".mjs"},
    "typescript": {".ts", ".cts", ".mts"},
    "tsx": {".tsx"},
    "rust": {".rs"},
}
# What the rewrite plan also parses when such a file is named directly (`.tsx` as tsx).
_PLAN_ONLY_SUFFIXES = {"python": {".pyw"}, "typescript": {".tsx"}}


def _stdout_is_json_payload(stdout: str) -> bool:
    if not stdout:
        return False
    try:
        return isinstance(json.loads(stdout), list)
    except json.JSONDecodeError:
        return False


_DEFAULT_AST_GREP_COMMAND_TIMEOUT_SECONDS = 60.0
_AST_GREP_COMMAND_TIMEOUT_ENV = "TG_AST_GREP_TIMEOUT_SECONDS"
# Windows CreateProcessW rejects command lines longer than 32,767 UTF-16 code units
# (including the terminating NUL) with WinError 206. Keep each ast-grep invocation
# comfortably below that limit across all platforms.
_MAX_COMMAND_LINE_CHARS = 24_000


def _utf16_command_line_units(cmd: list[str]) -> int:
    # Include +1 for the terminating UTF-16 NUL code unit required by CreateProcessW.
    # surrogatepass: a POSIX file name that is not UTF-8 holds lone surrogates.
    return len(subprocess.list2cmdline(cmd).encode("utf-16-le", "surrogatepass")) // 2 + 1


def _batch_file_paths(
    base_cmd: list[str],
    file_paths: list[str],
    *,
    max_command_chars: int = _MAX_COMMAND_LINE_CHARS,
) -> list[list[str]]:
    if not file_paths:
        if _utf16_command_line_units(base_cmd) > max_command_chars:
            raise BackendExecutionError(
                f"ast-grep base command exceeds the {max_command_chars} UTF-16 code-unit limit"
            )
        return [[]]

    base_units = _utf16_command_line_units(base_cmd)
    batches: list[list[str]] = []
    current_batch: list[str] = []
    current_units = base_units

    for path in file_paths:
        # +1 accounts for the separating space inserted by list2cmdline.
        arg_units = _utf16_command_line_units([path])
        if base_units + arg_units > max_command_chars:
            raise BackendExecutionError(
                "ast-grep command with a single file path exceeds the "
                f"{max_command_chars} UTF-16 code-unit limit"
            )
        if current_batch and current_units + arg_units > max_command_chars:
            batches.append(current_batch)
            current_batch = [path]
            current_units = base_units + arg_units
        else:
            current_batch.append(path)
            current_units += arg_units

    if current_batch:
        batches.append(current_batch)
    return batches


# `--inspect entity` writes `sg: ...` lines on stderr. Each must be whole on one line: a file name
# with a line break then leaves a cut-off record or a last line that still ends like one.
_TRACED_FILE = re.compile(r"sg: entity\|file\|(.*): (?:language=\w+|skipped=(\w+))")
_FILE_COUNTS = re.compile(r"sg: summary\|file: scannedFileCount=(\d+),skippedFileCount=(\d+)")
_PROJECT = re.compile(r"sg: summary\|project: isProject=(?:false|true,projectDir=.*)")
# What ast-grep 0.40.5 and 0.42.1 write on stderr besides the trace in a search that ran.
_AST_GREP_MESSAGE = re.compile(
    r"ERROR: .*\(os error \d+\)|ERROR: File system loop found: .*"
    r"|Warning: Pattern contains an ERROR node and may cause unexpected results\."
    r"|Help: ast-grep parsed the pattern .*|See also: https://ast-grep\.github\.io/\S*|"
)
_ENDS_LIKE_RECORD = re.compile(r": (?:language|skipped)=\w+$")


@dataclass
class ScanReport:
    """What ast-grep said about the files of one search."""

    files: list[str] = field(default_factory=list)  # as ast-grep named them
    skipped: int = 0  # how many it could not search
    reasons: list[tuple[str, str]] = field(default_factory=list)  # which, if it said
    missing: int = 0  # counted as scanned, but not named
    unlisted: list[str] = field(default_factory=list)  # passed by name and not named
    piped: list[str] = field(default_factory=list)  # tg read these itself
    unusable: bool = False  # a trace did not hold together
    unsupported: bool = False


def _read_trace(
    stderr: str, report: ScanReport, *, failed: bool = False, by_name: frozenset[str] = frozenset()
) -> str:
    """Add the trace in ``stderr`` to ``report``; return the rest of ``stderr``.

    A file name can spell out trace lines, so a trace is used only if every line is explained:
    a record, one file summary, or a known message; and the counts add up. With files passed
    ``by_name`` they can have slack (one may be counted and not listed), so a record must then
    be one of those names or a file. Looking up all 20,000 records would cost seconds.
    """
    rest: list[str] = []
    files: list[str] = []
    reasons: list[tuple[str, str]] = []
    summaries: list[tuple[int, int]] = []
    projects = 0
    trusted = True
    for raw in stderr.split("\n"):  # not splitlines: a name may hold other separators
        line = raw.removesuffix("\r")
        if record := _TRACED_FILE.fullmatch(line):
            if record[2]:
                reasons.append((record[1], record[2]))
            else:
                files.append(record[1])
            # A name that is not UTF-8 is printed with U+FFFD, so it cannot be looked up.
            if by_name and record[1] not in by_name:
                trusted = trusted and ("\ufffd" in record[1] or os.path.isfile(record[1]))
        elif counts := _FILE_COUNTS.fullmatch(line):
            summaries.append((int(counts[1]), int(counts[2])))
        else:
            if _PROJECT.fullmatch(line):
                projects += 1
            else:
                rest.append(raw)
                trusted = trusted and bool(_AST_GREP_MESSAGE.fullmatch(line))
            trusted = trusted and not _ENDS_LIKE_RECORD.search(line)
    named = files + [path for path, _ in reasons]
    if len(summaries) != 1 or projects > 1 or len(set(named)) != len(named):
        trusted = False
    else:
        scanned, skipped = summaries[0]
        trusted = trusted and len(named) <= scanned and len(reasons) <= skipped <= scanned
    if trusted:
        report.files += files
        report.reasons += reasons
        report.skipped += skipped
        report.missing += scanned - len(named)
    else:
        report.unusable = True
    if trusted or failed:  # a failed run keeps its text: it may be the only error message
        return "\n".join(rest)
    # Only what came before the first trace line cannot be part of a file name.
    return stderr.split("sg: ", 1)[0]


def _is_ast_grep_sg_binary(binary: str) -> bool:
    try:
        result = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=False,
            check=False,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return False
    try:
        stdout = decode_protocol_output(result.stdout)
    except UnicodeDecodeError:
        return False
    version_text = f"{stdout}\n{decode_diagnostic_output(result.stderr)}".lower()
    # #90(b): require a clean exit too, not just the "ast-grep" marker. A broken
    # shim (e.g. a Windows `ast-grep.exe` invoked under WSL/Linux that exits 127)
    # can print an error whose text still contains "ast-grep" -- the marker-only
    # check would then mis-trust it, making is_available() (and `tg doctor`) report
    # available:true for a binary that cannot actually run. A real `ast-grep
    # --version` exits 0, so gate on that to stay honest and fail-closed.
    return result.returncode == 0 and "ast-grep" in version_text


def _ast_grep_command_timeout_seconds() -> float:
    raw_timeout = os.environ.get(_AST_GREP_COMMAND_TIMEOUT_ENV)
    if raw_timeout:
        try:
            parsed_timeout = float(raw_timeout)
        except ValueError:
            parsed_timeout = 0.0
        if parsed_timeout > 0:
            return parsed_timeout
    return _DEFAULT_AST_GREP_COMMAND_TIMEOUT_SECONDS


class AstGrepWrapperBackend(ComputeBackend):
    """
    A backend that seamlessly delegates to the native `ast-grep` (sg) binary
    when installed on the system, specifically for one-off CLI AST queries.
    This bypasses the heavy PyTorch Geometric setup for simple, fast structural searches.
    """

    # Set `collect_scan` before a search to get `scan_report` for it.
    collect_scan = False
    scan_report: ScanReport | None = None

    def __init__(self) -> None:
        self._resolved_binary_name: str | None = None
        self._refused_script: str | None = None
        self._pattern_problems: dict[tuple[str, str], str] = {}

    def is_available(self) -> bool:
        return self._get_binary_name() != "ast-grep"

    def _find_program(self, name: str) -> str | None:
        """``name`` from PATH as a program. An npm script gives way to the .exe it starts."""
        from tensor_grep.io.executable_paths import resolve_executable_path

        found = resolve_executable_path(name)
        if found is None or os.name != "nt":
            return found
        script = Path(found)  # links are already resolved
        suffix = script.suffix.lower()
        # npm writes `x.cmd` beside an extensionless shell script of the same name.
        if suffix not in {".cmd", ".bat"} and (
            suffix or not script.with_name(f"{script.name}.cmd").is_file()
        ):
            return found
        # A batch file runs through cmd.exe, which would re-read the search pattern.
        package = script.parent / "node_modules" / "@ast-grep" / "cli"
        # npm 12 blocks the install script that copies the program up from its platform package.
        nested = (package / "node_modules" / "@ast-grep").glob("cli-win32-*/ast-grep.exe")
        for program in (package / "ast-grep.exe", *nested):
            # Looking the full path up again follows its links and applies the same folder rule.
            exe = resolve_executable_path(str(program)) if program.is_file() else None
            if exe and exe.lower().endswith(".exe"):
                return exe
        if self._refused_script is None:
            self._refused_script = (
                f"the script {script} cannot be used; install a real ast-grep.exe, "
                "for example with `pip install ast-grep-cli`"
            )
        return None

    def _unavailable_message(self) -> str:
        message = "AstGrepWrapperBackend requires the 'ast-grep' binary to be installed."
        return f"{message} ({self._refused_script})" if self._refused_script else message

    def _get_binary_name(self) -> str:
        if self._resolved_binary_name is not None:
            return self._resolved_binary_name

        # #130(b): every which()-resolved candidate must PROBE-RUN before being
        # trusted, not just the sg/sg.exe aliases. A broken npm shim literally
        # named `ast-grep`/`ast-grep.exe` (e.g. a Windows shim invoked under
        # WSL/Linux, exiting 127) previously resolved via shutil.which() alone
        # on the first two branches with no probe -- making is_available() (and
        # therefore `tg doctor`) report available:true for a binary that cannot
        # actually run. Gate all four branches on the same probe used below.
        if ast_grep_path := self._find_program("ast-grep"):
            if _is_ast_grep_sg_binary(ast_grep_path):
                self._resolved_binary_name = ast_grep_path
                return self._resolved_binary_name
        if ast_grep_exe_path := self._find_program("ast-grep.exe"):
            if _is_ast_grep_sg_binary(ast_grep_exe_path):
                self._resolved_binary_name = ast_grep_exe_path
                return self._resolved_binary_name
        if sg_exe_path := self._find_program("sg.exe"):
            if _is_ast_grep_sg_binary(sg_exe_path):
                self._resolved_binary_name = sg_exe_path
                return self._resolved_binary_name
        if sg_path := self._find_program("sg"):
            if _is_ast_grep_sg_binary(sg_path):
                self._resolved_binary_name = sg_path
                return self._resolved_binary_name
        if self._refused_script:
            logging.getLogger(__name__).warning(self._refused_script)
        self._resolved_binary_name = "ast-grep"
        return self._resolved_binary_name

    def _build_command(
        self, pattern: str, paths: list[str], config: SearchConfig | None = None
    ) -> tuple[list[str], AbstractContextManager[object]]:
        lang = normalize_ast_language(config.lang) if config and config.lang else None
        selector = config.ast_selector if config else None
        strictness = config.ast_strictness if config else None
        globs = list(config.glob or []) if config else []
        stdin_enabled = bool(config.ast_stdin) if config else False
        if ("\n" in pattern or "\r" in pattern) and (
            selector or strictness or globs or stdin_enabled
        ):
            raise BackendExecutionError(
                "ast-grep semantic run options (--selector, --strictness, --stdin, --globs) "
                "are not supported for multiline patterns"
            )
        if "\n" not in pattern and "\r" not in pattern:
            cmd = [self._get_binary_name(), "run", "--json", "-p", pattern]
            if lang:
                cmd.extend(["--lang", lang])
            if selector:
                cmd.extend(["--selector", selector])
            if strictness:
                cmd.extend(["--strictness", strictness])
            for glob in globs:
                cmd.extend(["--globs", glob])
            if stdin_enabled:
                cmd.append("--stdin")
            else:
                # CWE-88 / native-argv flag injection: a user-supplied path that
                # looks like a flag (e.g. "-U" / "--update-all") would otherwise
                # be parsed by ast-grep's clap CLI as its auto-fix flag, turning
                # a read-only scan into a file rewrite. The "--" sentinel forces
                # everything after it to be treated as a positional path.
                cmd.append("--")
                cmd.extend(paths)
            return cmd, nullcontext()

        context = TemporaryDirectory(prefix="tg_ast_wrapper_rule_")
        temp_dir = Path(context.name)
        rule_file = temp_dir / "inline_rule.yml"
        lang_value = lang or "python"
        encoded_pattern = (
            json
            .dumps(pattern, ensure_ascii=False)
            .replace("\x85", "\\u0085")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        rule_file.write_text(
            "\n".join([
                "id: inline-rule",
                f"language: {lang_value}",
                "rule:",
                f"  pattern: {encoded_pattern}",
                "",
            ]),
            encoding="utf-8",
        )
        # CWE-88: "--" sentinel prevents a user path like "-U" / "--update-all"
        # from being interpreted as ast-grep's auto-fix flag (see comment above).
        cmd = [self._get_binary_name(), "scan", "--json", "--rule", str(rule_file), "--", *paths]
        return cmd, context

    @staticmethod
    def _effective_lang(config: SearchConfig | None) -> str:
        """The normalized language a search runs under ('' when none was given)."""
        try:
            return normalize_ast_language(config.lang) if config and config.lang else ""
        except ValueError:
            return ""

    def _record_pattern_problem(
        self, pattern: str, result: subprocess.CompletedProcess[str], lang: str
    ) -> None:
        """Remember a malformed-pattern signal seen on the ACTUAL search invocation (any pattern,
        multiline included): ast-grep's 'Pattern contains an ERROR node' stderr warning, or --
        for a multiline pattern, which is compiled from a tg-generated inline rule -- a nonzero
        'Cannot parse rule' failure. The message is constant for the latter (stderr names a
        temp-file path). Never raises."""
        raw_stderr = getattr(result, "stderr", "")
        if not isinstance(raw_stderr, str):
            return
        stderr = raw_stderr.lower()
        if "pattern contains an error node" in stderr:
            for line in (result.stderr or "").splitlines():
                if "pattern contains an error node" in line.lower():
                    self._pattern_problems[(lang, pattern)] = line.strip()
                    return
        multiline = "\n" in pattern or "\r" in pattern
        if multiline and getattr(result, "returncode", 0) != 0 and "cannot parse rule" in stderr:
            self._pattern_problems[(lang, pattern)] = (
                "Pattern contains an ERROR node: ast-grep could not parse the multiline pattern"
            )

    def pattern_warning(self, pattern: str, config: SearchConfig | None = None) -> str | None:
        """Return a malformed-pattern message for ``pattern``, or None when it is valid.

        Prefers the signal already captured from the real search invocation (any pattern,
        multiline included); otherwise the pattern is probed with an empty-stdin run, INDEPENDENT
        of whether any file was scanned. The probe result is an explicit ALLOWLIST:

        - exit 0 without an 'ERROR node' warning, or a clean exit 1 (empty stderr): valid -> None;
        - the 'Pattern contains an ERROR node' warning, exit 8, or stderr naming a query/pattern
          parse failure: malformed -> a message (the MCP layer reports ``invalid_input``);
        - anything else (timeout, unexpected exit code): NOT valid -- raises
          ``BackendExecutionError`` so the caller reports an error instead of an empty success.

        An unavailable ast-grep or an unsupported language returns None (no probe possible)."""
        try:
            lang = normalize_ast_language(config.lang) if config and config.lang else None
        except ValueError:
            return None
        # A recorded problem belongs to ONE (language, pattern): the same text can be valid in
        # another language, so a record made for Python must never answer for JavaScript.
        recorded = self._pattern_problems.get((lang or "", pattern))
        if recorded:
            return recorded
        if not lang or not self.is_available():
            return None
        cmd = [self._get_binary_name(), "run", "--json", "-p", pattern, "--lang", lang, "--stdin"]
        result = self._run_ast_grep_command(cmd, input_text="")  # a timeout propagates
        returncode = getattr(result, "returncode", 1)
        stderr = (result.stderr or "").strip()
        for line in stderr.splitlines():
            if "pattern contains an error node" in line.lower():
                return line.strip()
        lowered = stderr.lower()
        if returncode == 8 or "cannot parse query" in lowered or "valid pattern" in lowered:
            return "Pattern could not be parsed as a valid ast-grep pattern"
        if returncode == 0 or (returncode == 1 and not stderr):
            return None
        raise BackendExecutionError(
            f"ast-grep pattern validation failed unexpectedly (exit {returncode})"
        )

    def _raise_for_nonzero(self, result: subprocess.CompletedProcess[str]) -> bool:
        """Return True when valid output accompanies an unreadable-path warning; False on a
        clean result. A genuine failure raises BackendExecutionError. See M10 audit."""
        raw_returncode = getattr(result, "returncode", 0)
        returncode = raw_returncode if isinstance(raw_returncode, int) else 0
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        # Audit HIGH: `stdout.startswith("[")` waived ANY nonzero exit whose stdout merely
        # began with `[`, so a killed/OOM'd sg subprocess emitting TRUNCATED JSON was masked
        # as a clean 0-match scan (the later json.loads then raised and was swallowed
        # downstream). Require a COMPLETE, parseable JSON list before waiving — a truncated
        # payload fails the parse and falls through to raise BackendExecutionError.
        if returncode in (0, 1) and not stderr and _stdout_is_json_payload(stdout):
            return False

        # ast-grep can report an unreadable individual path (a permission-denied directory, a
        # locked/vanished file) while still emitting valid findings on stdout. Some versions exit
        # nonzero for this and others exit 0, but both results cover only part of the requested tree.
        # Treat that as a non-fatal partial scan: keep the results and forward
        # the warning to stderr instead of aborting. A genuine failure (bad
        # config/rule, invalid language) does not match the access-warning
        # shape, so it still raises below.
        if _stdout_is_json_payload(stdout) and _stderr_is_only_path_access_warnings(stderr):
            print(
                f"tg: warning: skipped unreadable paths during ast scan: {stderr.splitlines()[0]}",
                file=sys.stderr,
            )
            return True

        # Some ast-grep versions report skipped paths on stderr while still exiting 0. The
        # structured output is valid, but it does not cover the requested tree, so preserve it
        # as partial evidence just as we do for the same warning with a nonzero exit.
        if returncode == 0:
            return False

        detail = stderr or stdout or "no error output"
        detail = detail.splitlines()[0]
        # Provide a cleaner hint when ast-grep rejects a --selector/--strictness
        # combination (exit 8) so callers can surface a structured error instead
        # of a raw traceback.
        if returncode == 8:
            raise BackendExecutionError(
                f"ast-grep rejected the query (exit 8): {detail}. "
                "This often means --selector does not match the pattern's AST node kind, "
                "or the pattern is not valid for the specified language."
            )
        raise BackendExecutionError(f"ast-grep failed with exit code {returncode}: {detail}")

    def _parse_result(
        self,
        stdout: str,
        *,
        partial: bool = False,
    ) -> SearchResult:
        matches: list[MatchLine] = []
        matched_files: list[str] = []
        seen_files: set[str] = set()

        try:
            data_list = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise BackendExecutionError(
                f"ast-grep returned malformed JSON on stdout (exit 0): {exc}"
            ) from exc
        if not isinstance(data_list, list):
            raise BackendExecutionError(
                "ast-grep returned an unexpected JSON shape on stdout (exit 0): "
                f"expected a list, got {type(data_list).__name__}"
            )

        for item in data_list:
            if not isinstance(item, dict):
                raise BackendExecutionError(
                    "ast-grep returned an unexpected item shape on stdout (exit 0): "
                    f"expected an object, got {type(item).__name__}"
                )
            file_path = str(item.get("file") or "")
            text = item.get("text", "")
            match_range = item.get("range")
            if not isinstance(match_range, dict):
                match_range = None
            meta_variables = item.get("metaVariables")
            if not isinstance(meta_variables, dict):
                meta_variables = None
            start = match_range.get("start", {}) if match_range is not None else {}
            if not isinstance(start, dict):
                start = {}
            end = match_range.get("end", {}) if match_range is not None else {}
            if not isinstance(end, dict):
                end = {}
            raw_line = start.get("line", 0)
            if isinstance(raw_line, bool) or not isinstance(raw_line, int) or raw_line < 0:
                raise BackendExecutionError(
                    "ast-grep returned an unexpected range.start.line value on stdout (exit 0): "
                    f"expected a non-negative integer, got {raw_line!r}"
                )
            line_num = raw_line + 1  # 0-indexed to 1-indexed
            # M16 F1: ast-grep's REAL JSON wire carries the node's byte span
            # under `range.byteOffset.start/end` (verified against ast-grep
            # 0.42.1: `"range": {"byteOffset": {"start": 0, "end": 5},
            # "start": {"line": 0, "column": 0}, "end": {...}}` — `range.start`
            # has NO index field). Composite-rule accounting deduplicates by
            # NODE SPAN, so two distinct nodes on one line must carry distinct
            # spans.
            byte_offset = match_range.get("byteOffset") if match_range is not None else None
            if not isinstance(byte_offset, dict):
                byte_offset = None
            start_byte: int | None = None
            end_byte: int | None = None
            if byte_offset is not None:
                raw_start_byte = byte_offset.get("start")
                raw_end_byte = byte_offset.get("end")
                if (
                    isinstance(raw_start_byte, bool)
                    or not isinstance(raw_start_byte, int)
                    or isinstance(raw_end_byte, bool)
                    or not isinstance(raw_end_byte, int)
                    or raw_start_byte < 0
                    or raw_end_byte < 0
                    or raw_end_byte < raw_start_byte
                ):
                    raise BackendExecutionError(
                        "ast-grep returned an unexpected range.byteOffset value on stdout "
                        f"(exit 0): expected non-negative integers with end >= start, got "
                        f"({raw_start_byte!r}, {raw_end_byte!r})"
                    )
                start_byte = raw_start_byte
                end_byte = raw_end_byte

            matches.append(
                MatchLine(
                    line_number=line_num,
                    text=text,
                    file=file_path,
                    start_byte=start_byte,
                    end_byte=end_byte,
                    range=match_range,
                    meta_variables=meta_variables,
                    citation_matched=True,
                )
            )
            if file_path and file_path not in seen_files:
                seen_files.add(file_path)
                matched_files.append(file_path)

        result = SearchResult(
            matches=matches,
            matched_file_paths=matched_files,
            total_files=len(matched_files),
            total_matches=len(matches),
            routing_backend="AstGrepWrapperBackend",
            routing_reason="ast_grep_json",
            routing_distributed=False,
            routing_worker_count=1,
        )
        if partial:
            # M10 audit: an ast-grep scan that skipped unreadable paths (per-path access
            # failure) is an INCOMPLETE result -- mark it exactly like the rg twin
            # (ripgrep_backend.py: result_incomplete=True + class "unreadable_path") so no
            # consumer trusts it as exhaustive.
            result.result_incomplete = True
            result.incomplete_reason = "ast-grep skipped unreadable paths during the scan"
            result.incomplete_reason_class = "unreadable_path"
        return result

    @staticmethod
    def _cap_to_max_count(result: SearchResult, config: SearchConfig | None) -> SearchResult:
        """H6: cap `result` to `config.max_count`, matching cpu_backend/rust's
        per-file (per-call) cap semantics instead of returning every structural
        match ast-grep found."""
        max_count = config.max_count if config else None
        if max_count is None or len(result.matches) <= max_count:
            return result
        result.matches = result.matches[:max_count]
        result.total_matches = len(result.matches)
        matched_files_capped: list[str] = []
        seen_files_capped: set[str] = set()
        for match in result.matches:
            if match.file and match.file not in seen_files_capped:
                seen_files_capped.add(match.file)
                matched_files_capped.append(match.file)
        result.matched_file_paths = matched_files_capped
        result.total_files = len(matched_files_capped)
        return result

    def _parse_json_items(self, stdout: str) -> list[dict[str, Any]]:
        try:
            loaded = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise BackendExecutionError(
                f"ast-grep returned malformed JSON on stdout (exit 0): {exc}"
            ) from exc
        if not isinstance(loaded, list):
            raise BackendExecutionError(
                "ast-grep returned an unexpected JSON shape on stdout (exit 0): "
                f"expected a list, got {type(loaded).__name__}"
            )
        return [item for item in loaded if isinstance(item, dict)]

    def _run_ast_grep_command(
        self,
        cmd: list[str],
        *,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        timeout_seconds = _ast_grep_command_timeout_seconds()
        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=False,
                check=False,
                input=input_text.encode("utf-8") if input_text is not None else b"",
                timeout=timeout_seconds,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
            try:
                stdout = decode_protocol_output(completed.stdout)
            except UnicodeDecodeError as exc:
                raise BackendExecutionError(
                    "ast-grep command returned invalid UTF-8 protocol output."
                ) from exc
            stderr = decode_diagnostic_output(completed.stderr)
            return subprocess.CompletedProcess(
                completed.args,
                completed.returncode,
                stdout=stdout,
                stderr=stderr,
            )
        except subprocess.TimeoutExpired as exc:
            raise BackendExecutionError(
                "ast-grep command timed out after "
                f"{timeout_seconds:g}s; set {_AST_GREP_COMMAND_TIMEOUT_ENV} to adjust."
            ) from exc
        except UnicodeDecodeError as exc:
            raise BackendExecutionError(
                "ast-grep command returned invalid UTF-8 protocol output."
            ) from exc
        except OSError as exc:
            raise BackendExecutionError(f"ast-grep command failed to run: {exc}") from exc

    def _run_listing_files(self, cmd: list[str], lang: str) -> subprocess.CompletedProcess[str]:
        """Run a path search; when asked, record what ast-grep says about its files."""
        if not self.collect_scan:
            return self._run_ast_grep_command(cmd, input_text=None)
        report = self.scan_report = self.scan_report or ScanReport()
        if report.unsupported:
            return self._run_ast_grep_command(cmd, input_text=None)
        paths = cmd[cmd.index("--") + 1 :]
        # `scan` names only the files it could read, so a multiline pattern lists through `run`.
        listing = cmd
        if cmd[1] == "scan":
            listing = [cmd[0], "run", "--json", "-p", "tg_list_files", "--lang", lang, "--", *paths]
        traced = [*listing[:2], "--inspect", "entity", *listing[2:]]
        result = self._run_ast_grep_command(traced, input_text=None)
        if result.returncode == 2 and "'--inspect'" in result.stderr:
            print(
                "tg: warning: this ast-grep cannot list the files it scanned, so files it could "
                "not decode are not reported; upgrade to ast-grep 0.39 or newer.",
                file=sys.stderr,
            )
            report.unsupported = True
            return self._run_ast_grep_command(cmd, input_text=None)
        # A rejected query has no file list, and `_raise_for_nonzero` reports it.
        failed = result.returncode not in (0, 1)
        target = ScanReport() if failed else report
        files_before, reasons_before = len(target.files), len(target.reasons)
        missing_before = target.missing
        by_name = frozenset(paths if any(os.path.isfile(path) for path in paths) else ())
        stderr = _read_trace(result.stderr, target, failed=failed, by_name=by_name)
        if target.missing > missing_before:
            named = target.files[files_before:]
            named += [path for path, _ in target.reasons[reasons_before:]]
            unnamed = Counter(paths) - Counter(named)
            target.unlisted.extend(unnamed.elements())
        if listing is not cmd:
            return self._run_ast_grep_command(cmd, input_text=None)
        return subprocess.CompletedProcess(result.args, result.returncode, result.stdout, stderr)

    def search_project(self, root_path: str, config_path: str) -> dict[str, SearchResult]:
        if not self.is_available():
            raise BackendExecutionError(self._unavailable_message())

        try:
            result = self._run_ast_grep_command([
                self._get_binary_name(),
                "scan",
                "--json",
                "--config",
                config_path,
                # CWE-88: "--" sentinel prevents a user-supplied root_path like
                # "-U" / "--update-all" from being interpreted as ast-grep's
                # auto-fix flag (see comment on the run-command path above).
                "--",
                root_path,
            ])
        except BackendExecutionError:
            raise
        except Exception as e:
            raise BackendExecutionError(f"AstGrepWrapperBackend failed: {e}") from e

        partial = self._raise_for_nonzero(result)
        grouped_matches: dict[str, list[dict[str, Any]]] = {}
        for item in self._parse_json_items(result.stdout):
            rule_id = item.get("ruleId") or item.get("rule_id")
            if not isinstance(rule_id, str) or not rule_id.strip():
                continue
            grouped_matches.setdefault(rule_id, []).append(item)

        aggregate = SearchResult(matches=[], total_files=0, total_matches=0)
        if partial:
            aggregate.result_incomplete = True
            aggregate.incomplete_reason = "ast-grep skipped unreadable paths during the scan"
            aggregate.incomplete_reason_class = "unreadable_path"
        grouped_results = _AstProjectResults(aggregate)
        for rule_id, items in grouped_matches.items():
            grouped_results[rule_id] = self._parse_result(json.dumps(items), partial=partial)
        return grouped_results

    @staticmethod
    def _match_dedup_key(match: MatchLine) -> tuple[object, ...]:
        start_col: object = None
        end_col: object = None
        if isinstance(match.range, dict):
            start_pos = match.range.get("start")
            end_pos = match.range.get("end")
            if isinstance(start_pos, dict):
                start_col = start_pos.get("column")
            if isinstance(end_pos, dict):
                end_col = end_pos.get("column")
        return (
            match.file,
            match.line_number,
            match.start_byte,
            match.end_byte,
            start_col,
            end_col,
            match.text,
        )

    @classmethod
    def _merge_results(cls, results: list[SearchResult]) -> SearchResult:
        matches: list[MatchLine] = []
        seen_matches: set[tuple[object, ...]] = set()
        matched_files: list[str] = []
        seen_files: set[str] = set()
        partial = False

        for batch_result in results:
            if batch_result.result_incomplete:
                partial = True
            for match in batch_result.matches:
                dedup_key = cls._match_dedup_key(match)
                if dedup_key in seen_matches:
                    continue
                seen_matches.add(dedup_key)
                matches.append(match)
                if match.file and match.file not in seen_files:
                    seen_files.add(match.file)
                    matched_files.append(match.file)

        merged = SearchResult(
            matches=matches,
            matched_file_paths=matched_files,
            total_files=len(matched_files),
            total_matches=len(matches),
            routing_backend="AstGrepWrapperBackend",
            routing_reason="ast_grep_json",
            routing_distributed=False,
            routing_worker_count=1,
        )
        if partial:
            merged.result_incomplete = True
            merged.incomplete_reason = "ast-grep skipped unreadable paths during the scan"
            merged.incomplete_reason_class = "unreadable_path"
        return merged

    def _select_files(
        self, paths: list[str], config: SearchConfig | None
    ) -> tuple[list[str], list[str], list[str]]:
        """Split ``paths`` into files read by name, by name as tsx, and through stdin.

        A directory becomes the files the rewrite plan reads there, so both see one file set.
        Without a native language, with an extension that predates ``ast_source_files``, or with
        ``--globs`` (which cannot be combined with a rewrite, and which may re-include ignored
        files), the paths are returned as given and ast-grep walks them itself.
        """
        lang = self._effective_lang(config)
        try:
            from tensor_grep.rust_core import ast_source_files
        except ImportError:
            return paths, [], []
        if lang not in _AST_GREP_SUFFIXES or (config and config.glob):
            return paths, [], []

        known = _AST_GREP_SUFFIXES[lang]
        parsed = known | _PLAN_ONLY_SUFFIXES.get(lang, set())
        named: list[str] = []
        tsx: list[str] = []
        piped: list[str] = []

        def place(file: str, *, listed: bool) -> None:
            suffix = Path(file).suffix
            # One named file goes through stdin: `languageGlobs` may hide it from `--lang tsx`.
            by_name = listed or len(paths) > 1
            if by_name and suffix not in known and suffix == ".tsx" and suffix in parsed:
                tsx.append(file)
            elif suffix not in known and (listed or suffix.lower() in parsed):
                piped.append(file)
            else:
                named.append(file)

        for path in paths:
            if not os.path.isdir(path):
                place(path, listed=False)
                continue
            try:
                found = ast_source_files([path], lang)
            except RuntimeError:
                # The plan cannot run on this tree; ast-grep reports what it could not read.
                named.append(path)
                continue
            for file in found:
                place(file.removeprefix(f".{os.sep}").removeprefix("./"), listed=True)
        return named, tsx, piped

    def _only_tsx_rejects(
        self, result: subprocess.CompletedProcess[str], pattern: str, config: SearchConfig | None
    ) -> bool:
        """Whether a tsx run rejected a query that TypeScript accepts, such as ``<any>$A``.

        Such a query matches no `.tsx` file. One that TypeScript rejects too, or a broken project
        configuration, also exits 8 and raises here.
        """
        if result.returncode != 8:
            return False
        cmd, context = self._build_command(pattern, [], config=config)
        with context:
            self._raise_for_nonzero(
                self._run_ast_grep_command([*cmd[:-1], "--stdin"], input_text="")
            )
        return True

    def _search_piped(
        self, file_path: str, pattern: str, config: SearchConfig | None
    ) -> SearchResult:
        """Search one file through ``--stdin``, which parses it whatever its suffix is.

        shortcut: one ast-grep process per such file; batch them if `*.PY` trees make it slow.
        """
        lang = self._effective_lang(config)
        as_tsx = lang == "typescript" and file_path.lower().endswith(".tsx")
        run_config = replace(config or SearchConfig(), lang="tsx") if as_tsx else config
        try:
            source = Path(file_path).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return SearchResult(matches=[], total_files=0, total_matches=0)  # as by name
        except OSError:
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                result_incomplete=True,
                incomplete_reason="ast-grep skipped unreadable paths during the scan",
                incomplete_reason_class="unreadable_path",
            )
        cmd, context = self._build_command(pattern, [], config=run_config)
        with context:
            # The command ends with "--", after which the paths would follow.
            result = self._run_ast_grep_command([*cmd[:-1], "--stdin"], input_text=source)
            if as_tsx and self._only_tsx_rejects(result, pattern, config):
                return SearchResult(matches=[], total_files=0, total_matches=0)
            self._record_pattern_problem(pattern, result, self._effective_lang(run_config))
            partial = self._raise_for_nonzero(result)
            parsed = self._parse_result(result.stdout, partial=partial)
        parsed.matches = [replace(match, file=file_path) for match in parsed.matches]
        parsed.matched_file_paths = [file_path] if parsed.matches else []
        return parsed

    def search_many(
        self, file_paths: list[str], pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        validate_max_count(config)
        if not self.is_available():
            raise BackendExecutionError(self._unavailable_message())

        if config and (config.invert_match or config.word_regexp):
            # M8 audit (twin of ast_backend): the ast-grep wrapper implements no inverted /
            # whole-word MATCH semantics -- silently dropping `-v`/`-w` returned the wrong set.
            # Fail closed instead of silently returning the non-inverted matches.
            raise BackendExecutionError(
                "invert-match (-v) / word-regexp (-w) are not supported for AST structural "
                "search; use plain `tg search` for inverted or whole-word matching."
            )

        stdin_enabled = bool(config.ast_stdin) if config else False
        if not file_paths and not stdin_enabled:
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="AstGrepWrapperBackend",
                routing_reason="ast_grep_empty_paths",
            )

        try:
            if stdin_enabled:
                cmd, context = self._build_command(pattern, file_paths, config=config)
                with context:
                    result = self._run_ast_grep_command(
                        cmd,
                        input_text=config.ast_stdin_input if config else None,
                    )
                    self._record_pattern_problem(pattern, result, self._effective_lang(config))
                    partial = self._raise_for_nonzero(result)
                    return self._cap_to_max_count(
                        self._parse_result(result.stdout, partial=partial), config
                    )

            named, tsx, piped = self._select_files(file_paths, config)
            batch_results: list[SearchResult] = []
            # The plan parses `.tsx` as tsx also under `--lang typescript`.
            tsx_config = replace(config or SearchConfig(), lang="tsx")
            for files, run_config in ((named, config), (tsx, tsx_config)):
                if not files:  # with no paths at all ast-grep would search the current directory
                    continue
                base_cmd, context = self._build_command(pattern, [], config=run_config)
                with context:
                    for batch in _batch_file_paths(base_cmd, files):
                        result = self._run_listing_files(
                            [*base_cmd, *batch], self._effective_lang(run_config) or "python"
                        )
                        if run_config is tsx_config and self._only_tsx_rejects(
                            result, pattern, config
                        ):
                            break
                        self._record_pattern_problem(
                            pattern, result, self._effective_lang(run_config)
                        )
                        partial = self._raise_for_nonzero(result)
                        batch_results.append(self._parse_result(result.stdout, partial=partial))
            batch_results += [self._search_piped(path, pattern, config) for path in piped]
            if self.collect_scan:
                self.scan_report = self.scan_report or ScanReport()
                self.scan_report.piped.extend(piped)
            if len(batch_results) == 1 and not piped:
                return self._cap_to_max_count(batch_results[0], config)
            return self._cap_to_max_count(self._merge_results(batch_results), config)
        except BackendExecutionError:
            raise
        except Exception as e:
            raise BackendExecutionError(f"AstGrepWrapperBackend failed: {e}") from e

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        return self.search_many([file_path], pattern, config)
