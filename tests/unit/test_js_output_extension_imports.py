"""A NodeNext `.js` specifier names the `.ts` file; an unresolved relative import is a gap."""

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map


@pytest.mark.parametrize(
    ("written", "source"),
    [(".js", ".ts"), (".js", ".tsx"), (".mjs", ".mts"), (".cjs", ".cts")],
)
def test_output_extension_specifier_resolves_to_the_source(
    tmp_path: Path, written: str, source: str
) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    target = tmp_path / f"core{source}"
    target.write_text("export function pay() {}\n", encoding="utf-8")
    user = tmp_path / "use.ts"
    user.write_text(f"import {{ pay }} from './core{written}'\npay()\n", encoding="utf-8")

    importers = repo_map.build_file_importers(target, tmp_path)
    assert [Path(e["file"]).name for e in importers["importers"]] == ["use.ts"]
    imports = repo_map.build_file_imports(user)
    assert [Path(p).name for p in imports["resolved_files"]] == [target.name]
    callers = repo_map.build_symbol_callers("pay", tmp_path)["callers"]
    assert [Path(c["file"]).name for c in callers] == ["use.ts"]


def test_written_javascript_file_wins_over_the_typescript_one(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    for name in ("core.js", "core.ts"):
        (tmp_path / name).write_text("export function pay() {}\n", encoding="utf-8")
    (tmp_path / "use.ts").write_text("import { pay } from './core.js'\n", encoding="utf-8")

    assert repo_map.build_file_importers(tmp_path / "core.js", tmp_path)["importer_count"] == 1
    assert repo_map.build_file_importers(tmp_path / "core.ts", tmp_path)["importer_count"] == 0


def test_unresolved_relative_import_leaves_an_empty_answer_incomplete(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "core.ts").write_text("export const N = 1\n", encoding="utf-8")
    (tmp_path / "style.css").write_text("", encoding="utf-8")
    user = tmp_path / "use.ts"
    user.write_text(
        "import s from './style.css'\nimport x from './gone/core.js'\n", encoding="utf-8"
    )

    payload = repo_map.build_file_importers(tmp_path / "core.ts", tmp_path)
    assert payload["importer_count"] == 0
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "coverage_gap"
    gap = payload["resolution_gaps"][-1]
    assert (gap["affects_completeness"], gap["files_sample"]) == ("when_empty", ["use.ts"])

    user.write_text("import s from './style.css'\nimport x from './core.js'\n", encoding="utf-8")
    clean = repo_map.build_file_importers(tmp_path / "core.ts", tmp_path)
    assert clean["importer_count"] == 1 and not clean.get("result_incomplete")
    user.write_text("import s from './style.css'\nimport x from 'core'\n", encoding="utf-8")
    assert not repo_map.build_file_importers(tmp_path / "core.ts", tmp_path).get(
        "result_incomplete"
    )
