import csv
import io

from tensor_grep.cli.formatters.base import OutputFormatter
from tensor_grep.core.result import SearchResult, is_context_match


def _safe_cell(value: str) -> str:
    formula_markers = ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20")
    return (
        "'" + value
        if value.startswith(("\t", "\r", "\n")) or value.lstrip()[:1] in formula_markers
        else value
    )


class CsvFormatter(OutputFormatter):
    def format(self, result: SearchResult) -> str:
        output = io.StringIO()
        writer = csv.writer(output)
        if not result.matches and result.match_counts_by_file:
            writer.writerow(["file", "count"])
            for file_path, count in result.match_counts_by_file.items():
                writer.writerow([_safe_cell(file_path), count])
            return output.getvalue().rstrip("\r\n")
        writer.writerow(["file", "line_number", "text"])
        for match in result.matches:
            if is_context_match(match):
                continue
            writer.writerow([
                _safe_cell(match.file),
                match.line_number,
                _safe_cell(match.text.rstrip("\r\n")),
            ])
        return output.getvalue().rstrip("\r\n")
