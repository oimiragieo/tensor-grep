"""`tg importers` finds a file whatever its name holds and however its import is laid out."""

import time
from pathlib import Path

import pytest

from tensor_grep.cli import repo_map


def _importers(root: Path, target: str, text: str) -> list[str]:
    (root / "package.json").write_text("{}", encoding="utf-8")
    path = root / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("export function payIt() {}\n", encoding="utf-8")
    (root / "use.ts").write_text(text, encoding="utf-8", newline="\n")
    payload = repo_map.build_file_importers(path, root)
    return [Path(edge["file"]).name for edge in payload["importers"]]


@pytest.mark.parametrize(
    "name",
    [
        "chat-tree",
        "user.service",
        "a@b",
        "a+b",
        "[id]",
        "(group)",
        "$slug",
        "my file",
        "über",
        "my-dir/index",
    ],
)
def test_usual_file_name_characters(tmp_path: Path, name: str) -> None:
    specifier = "./" + name.removesuffix("/index")
    for suffix in ("", ".js"):
        spelled = specifier if not suffix else f"./{name}{suffix}"
        text = f"import {{ payIt }} from '{spelled}'\npayIt()\n"
        assert _importers(tmp_path, f"{name}.ts", text) == ["use.ts"], spelled


def test_dotted_name_is_not_read_as_an_extension(tmp_path: Path) -> None:
    (tmp_path / "user.ts").write_text("", encoding="utf-8")
    text = "import { payIt } from './user.service'\npayIt()\n"

    assert _importers(tmp_path, "user.service.ts", text) == ["use.ts"]
    assert repo_map.build_file_importers(tmp_path / "user.ts", tmp_path)["importers"] == []
    consumers = repo_map.build_symbol_callers("payIt", tmp_path)["import_graph_consumers"]
    assert [Path(str(item)).name for item in consumers] != []


@pytest.mark.parametrize(
    "text",
    [
        "import './core'\n",
        'import "./core"\n',
        "import {\n  payIt,\n  other as o,\n} from './core'\n",
        "import def, {\n  payIt\n} from './core'\n",
        "import *\n  as ns\n  from './core'\n",
        "import type {\n  T,\n} from './core'\n",
        "import type T from './core'\n",
        "export {\n  payIt,\n} from './core'\n",
        "export type {\n  T\n} from './core'\n",
        "export * from\n  './core'\n",
        "const a = require(\n  './core'\n)\n",
        "const {\n  payIt,\n} = require('./core')\n",
        "const a = await import(\n  './core',\n)\n",
        "import x /* note */ from './core'\n",
    ],
)
def test_import_statement_layouts(tmp_path: Path, text: str) -> None:
    assert _importers(tmp_path, "core.ts", text) == ["use.ts"]
    user = tmp_path / "use.ts"
    resolved = repo_map.build_file_imports(user)["resolved_files"]
    assert [Path(item).name for item in resolved] == ["core.ts"]
    assert repo_map._regex_imports_and_symbols(user)[0] == ["./core"]


def test_statements_do_not_run_into_each_other(tmp_path: Path) -> None:
    source = tmp_path / "use.ts"
    source.write_text(
        "export default thing\n"
        "import a from './a'\n"
        "export const text = 'from'\n"
        "export { b }\n"
        "import c from './c'\n"
        "const d = require('./d'); const e = 1\n"
        "load(require(name))\n",
        encoding="utf-8",
        newline="\n",
    )

    entries = repo_map._js_ts_imports_with_lines(source)

    assert [(e["line"], e["module"], e.get("dynamic", False)) for e in entries] == [
        (2, "./a", False),
        (5, "./c", False),
        (6, "./d", False),
        (7, "", True),
    ]


_HOSTILE = {
    "call-spaces": "require('a'" + " " * 100_000,
    "call-newlines": "require('a'" + "\n" * 100_000,
    "call-comma": "import('a'," + " " * 100_000,
    "call-open": "require(" + " " * 100_000,
    "names-without-end": "import {" + " name," * 100_000,
    "lines-without-end": "import {\n" * 20_000,
    "import-repeated": "import " * 20_000,
    "import-lines": "import\n" * 20_000,
    "import-gap": "import a" + "\n" * 50_000,
    "import-name": "import " + "a" * 100_000,
    "export-gap": "export {" + " " * 100_000,
    "export-from": "export * from" + " " * 100_000,
    "blank-lines": "\n" * 100_000 + "import",
    "quotes": "'" * 100_000,
    "brackets": "const h = " + "(" * 50_000,
    "bracket-pairs": "const h = (" + "()" * 50_000,
    "nested-brackets": "const h = " + "(" * 25_000 + ")" * 25_000,
    "typed": "const h: " + "a " * 50_000,
    "semicolons": ";" * 100_000,
    "semicolon-spaces": "; " * 50_000,
    "semicolon-imports": ";import {" * 20_000,
    "calls-on-one-line": "const {" + "require('a')," * 20_000,
    "call-comments-open": "import(/*" * 20_000,
    "call-comments": "import(" + "/* */" * 20_000,
}


@pytest.mark.parametrize("case", list(_HOSTILE))
def test_hostile_source_stays_fast(tmp_path: Path, case: str) -> None:
    source = tmp_path / "big.ts"
    source.write_text(_HOSTILE[case], encoding="utf-8", newline="\n")

    # Processor time, so a busy machine does not count; a quadratic pattern needs minutes here.
    started = time.process_time()
    repo_map._js_ts_imports_with_lines(source)
    repo_map._regex_imports_and_symbols(source)
    repo_map._regex_symbol_sources(source, "h")

    assert time.process_time() - started < 10
