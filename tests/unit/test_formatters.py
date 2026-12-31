import csv
import io
import json
from pathlib import Path

from tensor_grep.cli.formatters.csv_fmt import CsvFormatter
from tensor_grep.cli.formatters.json_fmt import JsonFormatter, NdjsonFormatter
from tensor_grep.cli.formatters.ripgrep_fmt import RipgrepFormatter
from tensor_grep.cli.formatters.table_fmt import TableFormatter
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import MatchLine, SearchResult


class TestFormatters:
    def setup_method(self):
        match = MatchLine(line_number=2, text="ERROR test", file="test.log")
        self.result = SearchResult(
            matches=[match],
            matched_file_paths=["test.log"],
            match_counts_by_file={"test.log": 1},
            total_files=1,
            total_matches=1,
            routing_backend="CuDFBackend",
            routing_reason="gpu_explicit_ids_cudf",
            routing_gpu_device_ids=[7, 3],
            routing_gpu_chunk_plan_mb=[(7, 256), (3, 512)],
            routing_distributed=True,
            routing_worker_count=2,
        )

    def test_should_format_lines(self):
        fmt = RipgrepFormatter()
        output = fmt.format(self.result)
        assert output == "2:ERROR test"

    def test_json_output_is_valid_json(self):
        fmt = JsonFormatter()
        output = fmt.format(self.result)
        parsed = json.loads(output)
        assert parsed["version"] == 1
        assert parsed["schema_version"] == 1
        assert parsed["total_matches"] == 1
        assert parsed["matched_file_paths"] == ["test.log"]
        assert parsed["match_counts_by_file"] == {"test.log": 1}
        assert parsed["matches"][0]["text"] == "ERROR test"
        assert parsed["sidecar_used"] is False
        assert parsed["routing_backend"] == "CuDFBackend"
        assert parsed["routing_reason"] == "gpu_explicit_ids_cudf"
        assert parsed["routing_gpu_device_ids"] == [7, 3]
        assert parsed["routing_gpu_chunk_plan_mb"] == [
            {"device_id": 7, "chunk_mb": 256},
            {"device_id": 3, "chunk_mb": 512},
        ]
        assert parsed["routing_distributed"] is True
        assert parsed["routing_worker_count"] == 2

    def test_ndjson_output_emits_one_json_object_per_match(self):
        fmt = NdjsonFormatter()
        output = fmt.format(self.result)
        rows = [json.loads(line) for line in output.splitlines()]

        assert len(rows) == 1
        assert rows[0]["version"] == 1
        assert rows[0]["schema_version"] == 1
        assert rows[0]["file"] == "test.log"
        assert rows[0]["line_number"] == 2
        assert rows[0]["text"] == "ERROR test"
        assert rows[0]["routing_backend"] == "CuDFBackend"
        assert rows[0]["routing_reason"] == "gpu_explicit_ids_cudf"
        assert rows[0]["routing_gpu_device_ids"] == [7, 3]
        assert rows[0]["routing_gpu_chunk_plan_mb"] == [
            {"device_id": 7, "chunk_mb": 256},
            {"device_id": 3, "chunk_mb": 512},
        ]

    def test_json_output_marks_gpu_fallback_as_not_proof(self):
        result = SearchResult(
            matches=[],
            total_files=0,
            total_matches=0,
            routing_backend="NativeCpuBackend",
            routing_reason="gpu-auto-fallback-cpu",
            requested_gpu_device_ids=[0],
            sidecar_used=False,
        )

        parsed = json.loads(JsonFormatter().format(result))

        assert parsed["gpu_proof"] is False
        assert parsed["gpu_evidence_status"] == "unsupported"
        assert parsed["native_gpu_unavailable"] is True
        assert "not GPU acceleration proof" in parsed["not_gpu_proof_reason"]

    def test_table_output_has_headers(self):
        fmt = TableFormatter()
        output = fmt.format(self.result)
        lines = output.splitlines()
        assert lines[0] == "File\tLine\tMatch"
        assert lines[1] == "test.log\t2\tERROR test"

    def test_csv_output_is_parseable(self):
        fmt = CsvFormatter()
        output = fmt.format(self.result)
        reader = csv.reader(io.StringIO(output))
        rows = list(reader)
        assert rows[0] == ["file", "line_number", "text"]
        assert rows[1] == ["test.log", "2", "ERROR test"]

    def test_csv_output_neutralizes_formula_text_and_filenames(self):
        result = SearchResult(
            matches=[
                MatchLine(line_number=1, text="=1+1", file="+cmd|' /C calc'!A0"),
                MatchLine(line_number=2, text=" @SUM(A1:A2)", file="-report.csv"),
            ],
            total_files=2,
            total_matches=2,
        )

        rows = list(csv.reader(io.StringIO(CsvFormatter().format(result))))

        assert rows[1:] == [
            ["'+cmd|' /C calc'!A0", "1", "'=1+1"],
            ["'-report.csv", "2", "' @SUM(A1:A2)"],
        ]

    def test_csv_output_neutralizes_control_unicode_whitespace_and_fullwidth_formulas(self):
        result = SearchResult(
            matches=[
                MatchLine(line_number=1, text="\t=1", file="\rfile"),
                MatchLine(line_number=2, text="\n+1", file="\u2003-foo"),
                MatchLine(line_number=3, text="\u00a0@SUM(A1:A2)", file="\u3000\uff1d1"),
                MatchLine(line_number=4, text="\uff0b1", file="\uff0d1"),
                MatchLine(line_number=5, text="\uff20SUM(A1:A2)", file="\uff1d1"),
                MatchLine(line_number=6, text="", file=""),
            ],
            total_files=6,
            total_matches=6,
        )

        rows = list(csv.reader(io.StringIO(CsvFormatter().format(result))))

        assert rows[1:] == [
            ["'\rfile", "1", "'\t=1"],
            ["'\u2003-foo", "2", "'\n+1"],
            ["'\u3000\uff1d1", "3", "'\u00a0@SUM(A1:A2)"],
            ["'\uff0d1", "4", "'\uff0b1"],
            ["'\uff1d1", "5", "'\uff20SUM(A1:A2)"],
            ["", "6", ""],
        ]

    def test_count_matches_mode_outputs_count(self):
        config = SearchConfig(count_matches=True)
        fmt = RipgrepFormatter(config=config)
        output = fmt.format(self.result)
        assert output == "1"

    def test_count_mode_outputs_per_file_counts_when_available(self):
        result = SearchResult(
            matches=[],
            matched_file_paths=["a.log", "b.log"],
            total_files=2,
            total_matches=3,
            match_counts_by_file={"a.log": 2, "b.log": 1},
        )
        config = SearchConfig(count=True)
        fmt = RipgrepFormatter(config=config)
        output = fmt.format(result)
        assert output.splitlines() == ["a.log:2", "b.log:1"]

    def test_column_mode_outputs_one_based_column(self):
        result = SearchResult(
            matches=[MatchLine(line_number=7, text="xx ERROR test", file="src\\app.py")],
            total_files=1,
            total_matches=1,
        )
        config = SearchConfig(column=True, query_pattern="ERROR", with_filename=True)

        output = RipgrepFormatter(config=config).format(result)

        assert output == "src\\app.py:7:4:xx ERROR test"

    def test_vimgrep_mode_outputs_file_line_column_text_with_path_separator(self):
        result = SearchResult(
            matches=[MatchLine(line_number=7, text="xx ERROR test", file="src\\app.py")],
            total_files=1,
            total_matches=1,
        )
        config = SearchConfig(vimgrep=True, path_separator="/", query_pattern="ERROR")

        output = RipgrepFormatter(config=config).format(result)

        assert output == "src/app.py:7:4:xx ERROR test"

    def test_binary_matches_emit_ripgrep_style_notice(self, tmp_path: Path):
        binary_file = tmp_path / "sample.bin"
        binary_file.write_bytes(b"some binary data\0hello\0more data")
        result = SearchResult(
            matches=[
                MatchLine(
                    line_number=1,
                    text="some binary data\0hello\0more data",
                    file=str(binary_file),
                )
            ],
            total_files=1,
            total_matches=1,
        )

        fmt = RipgrepFormatter(config=SearchConfig())

        # audit B19: ripgrep prints the NUL escape as "\0", not "/0".
        assert fmt.format(result) == 'binary file matches (found "\\0" byte around offset 16)'

    def test_binary_notice_sentinel_formats_clean_text_and_json(self):
        # Fixture text uses "\0" (not "/0") to match what `_binary_notice_text`/
        # `RipgrepFormatter._binary_notice` actually produce post-#263; this test itself only
        # exercises sentinel passthrough (the exact text is opaque to the formatters here).
        result = SearchResult(
            matches=[
                MatchLine(
                    line_number=1,
                    text='binary file matches (found "\\0" byte around offset 16)',
                    file="sample.bin",
                    meta_variables={"binary_notice": True},
                )
            ],
            total_files=1,
            total_matches=1,
            binary_match_files=1,
            routing_backend="RustCoreBackend",
            routing_reason="rust_binary_notice",
        )

        text_output = RipgrepFormatter(config=SearchConfig()).format(result)
        json_output = json.loads(JsonFormatter().format(result))
        ndjson_output = json.loads(NdjsonFormatter().format(result))

        assert text_output == 'binary file matches (found "\\0" byte around offset 16)'
        assert json_output["matches"][0]["text"] == text_output
        assert json_output["matches"][0]["metaVariables"] == {"binary_notice": True}
        assert json_output["binary_match_files"] == 1
        assert ndjson_output["text"] == text_output
        assert ndjson_output["metaVariables"] == {"binary_notice": True}
        assert ndjson_output["binary_match_files"] == 1

    def test_binary_matches_respect_text_mode(self, tmp_path: Path):
        binary_file = tmp_path / "sample.bin"
        binary_file.write_bytes(b"some binary data\0hello\0more data")
        result = SearchResult(
            matches=[
                MatchLine(
                    line_number=1,
                    text="some binary data\0hello\0more data",
                    file=str(binary_file),
                )
            ],
            total_files=1,
            total_matches=1,
        )

        fmt = RipgrepFormatter(config=SearchConfig(text=True, line_number=False))

        assert fmt.format(result) == "some binary data\0hello\0more data"


def test_csv_and_table_leave_out_context_lines() -> None:
    result = SearchResult(
        matches=[
            MatchLine(line_number=2, text="before", file="a.txt", rg_kind="context"),
            MatchLine(line_number=3, text="foo", file="a.txt", rg_kind="match"),
        ],
        total_files=1,
        total_matches=1,
    )
    assert CsvFormatter().format(result).splitlines() == ["file,line_number,text", "a.txt,3,foo"]
    assert TableFormatter().format(result).splitlines() == ["File\tLine\tMatch", "a.txt\t3\tfoo"]
