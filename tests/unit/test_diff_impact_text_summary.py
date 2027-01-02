"""The text summary of `tg diff-impact`."""

from pathlib import Path

import pytest

from tensor_grep.cli.diff_impact_payload import _emit_diff_impact_output, _empty_payload


def test_changed_files_counts_the_changed_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _empty_payload(tmp_path, "HEAD", False, partial=False)
    payload.update(changed_files=["a.py"], affected_files=["a.py", "b.py"], file_count=2)
    _emit_diff_impact_output(payload, json_output=False)
    out = capsys.readouterr().out
    assert "changed_files=1 " in out
    assert "affected_files=2 " in out


def test_an_error_prints_no_deadline_banner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _empty_payload(
        tmp_path, "nosuchref", False, partial=True, reason="git_diff_failed", error="bad revision"
    )
    _emit_diff_impact_output(payload, json_output=False)
    captured = capsys.readouterr()
    assert "deadline" not in captured.out + captured.err
    assert "Error: bad revision" in captured.err
