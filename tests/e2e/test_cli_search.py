import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers.byte_parity import run_bytes  # noqa: E402

pytestmark = pytest.mark.acceptance

CLI_SUBPROCESS_TIMEOUT_SECONDS = 20 if os.name == "nt" else 5


# Prints the file that sits beside the program.
_PRINT_BESIDE_CS = """
class P {
    static void Main() {
        var exe = System.Reflection.Assembly.GetEntryAssembly().Location;
        var bytes = System.IO.File.ReadAllBytes(exe + ".out");
        System.Console.OpenStandardOutput().Write(bytes, 0, bytes.Length);
    }
}
"""


class TestCLISearch:
    def _write_fake_rg_json_binary(self, tmp_path):
        data = {"path": {"text": "sample.log"}}
        elapsed = {"human": "0s", "nanos": 0, "secs": 0}
        counts = {"matched_lines": 1, "matches": 1, "searches": 1, "searches_with_match": 1}
        stats = {"bytes_printed": 0, "bytes_searched": 0, "elapsed": elapsed, **counts}
        line = {"lines": {"text": "ERROR from the fake rg\n"}, "line_number": 1}
        events = [
            {"type": "begin", "data": data},
            {"type": "match", "data": {**data, **line, "absolute_offset": 0, "submatches": []}},
            {"type": "summary", "data": {"elapsed_total": elapsed, "stats": stats}},
        ]
        if os.name == "nt":
            # A compiled program: a batch file in TG_RG_PATH is not used on this route.
            compiler = (
                Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
            )
            if not compiler.is_file():
                pytest.skip("no C# compiler to build a stand-in program")
            (tmp_path / "rg.cs").write_text(_PRINT_BESIDE_CS, encoding="utf-8")
            subprocess.run(
                [str(compiler), "/nologo", "/out:rg.exe", "rg.cs"],
                cwd=tmp_path,
                check=True,
                capture_output=True,
                timeout=60,
            )
            fake_rg = tmp_path / "rg.exe"
        else:
            fake_rg = tmp_path / "rg"
            fake_rg.write_text('#!/bin/sh\ncat "$0.out"\n', encoding="utf-8")
            fake_rg.chmod(0o755)
        (tmp_path / f"{fake_rg.name}.out").write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8", newline="\n"
        )
        return fake_rg

    def test_should_find_pattern_in_log_file(self, sample_log_file):
        """OUTER LOOP RED: The simplest possible E2E test."""
        # Raw bytes -- no text=True, which would silently translate a real `\r\n` in tg's
        # own stdout to `\n` on Windows before the line-count assertion below ever sees it
        # (task #262).
        result = run_bytes([
            sys.executable,
            "-m",
            "tensor_grep.cli.main",
            "search",
            "ERROR",
            str(sample_log_file),
        ])
        assert result.returncode == 0
        assert b"ERROR" in result.stdout
        assert result.stdout.count(b"\n") == 2  # Two ERROR lines

    def test_should_exit_1_when_no_matches(self, sample_log_file):
        result = run_bytes([
            sys.executable,
            "-m",
            "tensor_grep.cli.main",
            "search",
            "NONEXISTENT",
            str(sample_log_file),
        ])
        assert result.returncode == 1

    def test_should_emit_json_without_hanging(self, sample_log_file):
        result = run_bytes(
            [
                sys.executable,
                "-m",
                "tensor_grep.cli.main",
                "search",
                "ERROR",
                str(sample_log_file),
                "--json",
            ],
            timeout=CLI_SUBPROCESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 0
        # json.loads accepts raw bytes directly (RFC 8259 auto-detects the encoding) --
        # decodes strictly, no errors="replace" laundering of invalid bytes first.
        payload = json.loads(result.stdout)
        assert payload["total_matches"] == 2

    def test_should_emit_ripgrep_json_lines_when_format_rg_is_explicit(
        self, sample_log_file, tmp_path
    ):
        fake_rg = self._write_fake_rg_json_binary(tmp_path)
        env = os.environ.copy()
        env["TG_RG_PATH"] = str(fake_rg)
        result = run_bytes(
            [
                sys.executable,
                "-m",
                "tensor_grep.cli.main",
                "search",
                "--format",
                "rg",
                "--json",
                "ERROR",
                str(sample_log_file),
            ],
            env=env,
            timeout=CLI_SUBPROCESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 0
        events = [json.loads(line) for line in result.stdout.split(b"\n") if line.strip()]
        assert events[0]["type"] == "begin"
        # The real rg would answer with the file's own lines.
        matched = [e["data"]["lines"]["text"] for e in events if e["type"] == "match"]
        assert matched == ["ERROR from the fake rg\n"]
        assert events[-1]["type"] == "summary"
