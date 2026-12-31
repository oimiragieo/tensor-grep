from tensor_grep.cli.formatters.base import OutputFormatter
from tensor_grep.core.result import SearchResult, is_context_match


def _escape_tsv_cell(value: str) -> str:
    return value.replace("\t", r"\t").replace("\r", r"\r").replace("\n", r"\n")


class TableFormatter(OutputFormatter):
    def format(self, result: SearchResult) -> str:
        if not result.matches and result.match_counts_by_file:
            lines = ["File\tCount"]
            for file_path, count in result.match_counts_by_file.items():
                lines.append(f"{_escape_tsv_cell(file_path)}\t{count}")
            return "\n".join(lines)
        lines = ["File\tLine\tMatch"]
        for match in result.matches:
            if is_context_match(match):
                continue
            lines.append(
                f"{_escape_tsv_cell(match.file)}\t{match.line_number}\t"
                f"{_escape_tsv_cell(match.text)}"
            )
        return "\n".join(lines)
