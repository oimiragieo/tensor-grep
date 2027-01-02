"""A false "unresolved import" gap or definition is as wrong as a missing one."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tensor_grep.cli import repo_map, repo_map_lang_js
from tensor_grep.cli.navigation import imports as imports_module


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in {"package.json": "{}", **files}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


@pytest.mark.parametrize(
    ("target", "files"),
    [
        ("types.ts", {"lib/types.d.ts": "", "lib/use.ts": "import { a } from './types'\n"}),
        ("core.ts", {"lib/core.d.ts": "", "lib/use.ts": "import { a } from './core.js'\n"}),
        ("core.ts", {"lib/core.d.mts": "", "lib/use.ts": "import { a } from './core.mjs'\n"}),
        ("core.ts", {"lib/core.d.cts": "", "lib/use.ts": "import { a } from './core.cjs'\n"}),
        ("core.ts", {"lib/core.json": "{}", "lib/use.js": "const a = require('./core')\n"}),
        (
            "core.ts",
            {
                "lib/core/package.json": '{"main": "x.js"}',
                "lib/use.js": "const a = require('./core')\n",
            },
        ),
        ("core.ts", {"lib/core.svg": "", "lib/use.ts": "import a from './core.svg?react'\n"}),
        ("a.ts", {"lib/a.css": "", "lib/use.ts": "import s from './a.css?inline'\n"}),
        ("core.ts", {"lib/use.ts": "const t = `\nimport x from './core'\n`\n"}),
        ("core.ts", {"lib/use.ts": "/*\nimport x from './core'\n*/\nimport y from './core.css'\n"}),
        (
            "core.ts",
            {"lib/use.ts": "import x from './generated/api'\nimport z from './core.css'\n"},
        ),
    ],
)
def test_unrelated_or_resolvable_imports_leave_an_empty_answer_complete(
    tmp_path: Path, target: str, files: dict[str, str]
) -> None:
    pytest.importorskip("tree_sitter_typescript")
    _write(tmp_path, {f"src/{target}": "export const N = 1\n", **files})

    payload = repo_map.build_file_importers(tmp_path / "src" / target, tmp_path)

    assert payload["importer_count"] == 0
    assert not payload.get("result_incomplete"), payload.get("incomplete_reason")


@pytest.mark.parametrize(
    ("target", "specifier"),
    [
        ("core.ts", "./gone/core"),
        ("core.ts", "./gone/core.js?raw"),
        ("store/index.ts", "./gone/store"),
        ("store/index.ts", "./gone/store/index.js"),
    ],
)
def test_unresolved_import_that_could_name_the_target_is_a_gap(
    tmp_path: Path, target: str, specifier: str
) -> None:
    _write(
        tmp_path,
        {
            f"src/{target}": "export const N = 1\n",
            "lib/use.ts": f"import x from '{specifier}'\n",
        },
    )

    payload = repo_map.build_file_importers(tmp_path / "src" / target, tmp_path)

    assert payload.get("incomplete_reason_class") == "coverage_gap"


@pytest.mark.parametrize("deadline_passed", [False, True])
def test_unresolved_check_is_skipped_when_it_cannot_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deadline_passed: bool
) -> None:
    _write(tmp_path, {"core.ts": "", "use.ts": "import x from './core'\n"})
    repo = repo_map.build_repo_map(tmp_path)
    calls: list[object] = []
    monkeypatch.setattr(
        imports_module,
        "_js_ts_has_unresolved_relative_import",
        lambda *args: calls.append(args) or False,
    )

    payload = repo_map.build_file_importers_from_map(
        repo,
        tmp_path / "core.ts",
        deadline_monotonic=time.monotonic() - 1 if deadline_passed else None,
    )

    assert calls == []
    assert payload["importer_count"] == (0 if deadline_passed else 1)


_NOT_FUNCTIONS = """\
export const store = (() => {
  return {}
})()
export const ids = (rows.map((r) => r.id))
export const ready = (async () => {
  await go()
})()
/*
export const fake = () => 1
*/
const text = `
export const quoted = () => 1
`
"""


@pytest.mark.parametrize("grammar", [True, False])
def test_invoked_and_parenthesised_values_are_not_functions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grammar: bool
) -> None:
    names = ["store", "ids", "ready"]
    if grammar:
        pytest.importorskip("tree_sitter_typescript")
        names += ["fake", "quoted"]  # only the parser knows what is a comment or a string
    else:
        for parser in ("_javascript_parser", "_typescript_parser"):
            monkeypatch.setattr(repo_map, parser, lambda *args, **kwargs: None)
    _write(tmp_path, {"a.ts": _NOT_FUNCTIONS})

    for name in names:
        assert repo_map.build_symbol_defs(name, tmp_path)["definitions"] == [], name
        _, symbols = repo_map._regex_imports_and_symbols(tmp_path / "a.ts")
        if name not in {"fake", "quoted"}:
            assert name not in [s["name"] for s in symbols]
            assert repo_map._regex_symbol_sources(tmp_path / "a.ts", name) == []


def test_parameters_with_their_own_parentheses_are_still_found(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_typescript")
    _write(
        tmp_path,
        {
            "a.ts": "export const dflt = (x = f()) => x\n"
            "export const take = (cb: (a: number) => void) => cb(1)\n"
        },
    )

    for name in ("dflt", "take"):
        assert len(repo_map.build_symbol_defs(name, tmp_path)["definitions"]) == 1, name
        assert len(repo_map.build_symbol_source(name, tmp_path)["sources"]) == 1, name


_WITHOUT_GRAMMAR = """\
import sys, time
for name in ("tree_sitter", "tree_sitter_javascript", "tree_sitter_typescript"):
    sys.modules[name] = None
from tensor_grep.cli import repo_map, repo_map_lang_js
root = sys.argv[1]
for name in ("take", "dflt"):
    assert len(repo_map.build_symbol_defs(name, root)["definitions"]) == 1, name
    assert len(repo_map.build_symbol_source(name, root)["sources"]) == 1, name
hostile = repo_map.Path(root) / "hostile.ts"
for text in ("(" * 50000, "(" + "()" * 50000, "(" * 25000 + ")" * 25000):
    hostile.write_text("const h = " + text + "\\n", encoding="utf-8")
    started = time.perf_counter()
    repo_map._regex_imports_and_symbols(hostile)
    repo_map._regex_symbol_sources(hostile, "h")
    assert time.perf_counter() - started < 2
"""


def test_one_level_of_parentheses_is_read_without_a_grammar(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "a.ts": "export const take = (cb: (a: number) => void) => cb(1)\n"
            "const dflt = (x = f()) => x\n"
        },
    )
    source = Path(repo_map.__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", _WITHOUT_GRAMMAR, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("target", "text", "is_gap"),
    [
        ("index.ts", "import x from '../dist/index.js'\n", True),
        ("index.ts", "import x from '../dist/other.js'\n", False),
        ("core.ts", "/*\n*/ const q = await import('./gone/core')\n", True),
        ("core.ts", "const t = `\n${require('./gone/core')}`\n", True),
        ("core.ts", "const t = `a\n`; require('./gone/core')\n", True),
        ("core.ts", "const t = `\nimport x from './gone/core'\n`\n", False),
    ],
)
def test_gap_follows_the_specifier_and_not_the_line(
    tmp_path: Path, target: str, text: str, is_gap: bool
) -> None:
    pytest.importorskip("tree_sitter_typescript")
    _write(
        tmp_path,
        {f"src/{target}": "export const N = 1\n", "lib/use.ts": "import s from './x.css'\n" + text},
    )
    # The pre-filter must nominate lib/use.ts for the check to see it.
    payload = repo_map.build_file_importers(tmp_path / "src" / target, tmp_path)

    assert bool(payload.get("result_incomplete")) is is_gap, payload.get("incomplete_reason")


def test_jsx_specifier_is_satisfied_by_a_declaration_file(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "src/core.ts": "",
            "lib/core.d.ts": "",
            "lib/use.ts": "import a from './core.jsx'\n",
        },
    )

    payload = repo_map.build_file_importers(tmp_path / "src" / "core.ts", tmp_path)

    assert payload["importer_count"] == 0 and not payload.get("result_incomplete")


def test_specifiers_are_checked_once_and_quoted_ones_cost_no_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("tree_sitter_typescript")
    quoted = "import x from './gone/core'\n" * 200 + "".join(
        f"import x from './g{i}/core'\n" for i in range(200)
    )
    _write(
        tmp_path,
        {
            "src/core.ts": "",
            "ok/core.ts": "",
            "use.ts": "const t = `\n" + quoted + "`\n" + "import a from './ok/core'\n" * 200,
        },
    )
    scans: list[object] = []
    probes: list[str] = []
    scan = repo_map_lang_js._js_ts_specifiers_in_code
    candidates = repo_map_lang_js._js_ts_module_candidates
    monkeypatch.setattr(
        repo_map_lang_js,
        "_js_ts_specifiers_in_code",
        lambda path: scans.append(path) or scan(path),
    )
    monkeypatch.setattr(
        repo_map_lang_js,
        "_js_ts_module_candidates",
        lambda path, module: probes.append(module) or candidates(path, module),
    )

    found = repo_map_lang_js._js_ts_has_unresolved_relative_import(
        tmp_path / "use.ts", tmp_path / "src" / "core.ts"
    )

    assert (found, len(scans), probes) == (False, 1, ["./ok/core"])


@pytest.mark.parametrize(
    ("text", "is_gap"),
    [
        ("const ü = 'ééééééééé'; /* ü */ import('./gone/core')\n", True),
        ("const ü = `ééééééééé ${1}`; /* ü import x from './gone/core' */\n", False),
        ("const t = `é ${ /* é require('./gone/core') */ 1 }`\n", False),
        ("const t = `é ${ `é require('./gone/core')` }`\n", False),
        ("const t = `é ${ `é` + require('./gone/core') }`\n", True),
    ],
)
def test_quoted_text_is_located_by_bytes(tmp_path: Path, text: str, is_gap: bool) -> None:
    pytest.importorskip("tree_sitter_typescript")
    _write(tmp_path, {"src/core.ts": "", "use.ts": text})
    # `require(` inside a comment or template is still read as an entry by the line reader.
    found = repo_map_lang_js._js_ts_has_unresolved_relative_import(
        tmp_path / "use.ts", tmp_path / "src" / "core.ts"
    )

    assert found is is_gap


def test_the_deadline_stops_the_check_inside_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, {"core.ts": "", "use.ts": "import x from './gone/core'\n"})
    paths = (tmp_path / "use.ts", tmp_path / "core.ts")

    assert (
        repo_map_lang_js._js_ts_has_unresolved_relative_import(
            *paths, deadline_monotonic=time.monotonic() - 1
        )
        is None
    )

    monkeypatch.setattr(
        imports_module, "_js_ts_has_unresolved_relative_import", lambda *a, **k: None
    )
    payload = repo_map.build_file_importers(paths[1], tmp_path)
    assert payload["partial"] is True and payload["deadline_limit"]["deadline_exceeded"] is True
