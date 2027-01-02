"""Query suffixes, path aliases below ROOT, directory imports and calls with more arguments."""

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in {"package.json": "{}", **files}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def _importers(root: Path, target: str) -> list[str]:
    payload = repo_map.build_file_importers(root / target, root)
    return [Path(edge["file"]).name for edge in payload["importers"]]


@pytest.mark.parametrize(
    "specifier",
    [
        "./worker.ts?worker",
        "./worker?worker",
        "./worker.ts?raw",
        "./worker.js?url",
        "@/lib/worker.ts?worker",
    ],
)
def test_query_suffix_is_not_part_of_the_file_name(tmp_path: Path, specifier: str) -> None:
    target = "lib/worker.ts"
    user = "lib/use.ts"
    _write(
        tmp_path,
        {
            target: "export const N = 1\n",
            user: f"import W from '{specifier}'\n",
            "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./*"]}}}',
        },
    )

    assert _importers(tmp_path, target) == ["use.ts"]


@pytest.mark.parametrize(
    ("target", "specifier"),
    [
        ("libs/my-api.ts", "@/libs/my-api"),
        ("libs/[id]/page.tsx", "@/libs/[id]/page"),
        ("libs/(group)/page.tsx", "~/libs/(group)/page"),
        ("libs/my-api/index.ts", "@/libs/my-api"),
        ("libs/user.service.ts", "@/libs/user.service"),
    ],
)
def test_alias_from_a_tsconfig_below_root(tmp_path: Path, target: str, specifier: str) -> None:
    _write(
        tmp_path,
        {
            f"apps/web/src/{target}": "export const N = 1\n",
            "apps/web/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}',
            "apps/web/src/use.ts": f"import a from '{specifier}'\n",
            # Same words, other path segments.
            "apps/web/src/other.ts": "import b from '@/libs/my/api'\n",
        },
    )

    assert _importers(tmp_path, f"apps/web/src/{target}") == ["use.ts"]


@pytest.mark.parametrize(
    ("user", "specifier"),
    [
        ("feature/use.ts", "."),
        ("feature/use.ts", "./"),
        ("feature/deep/use.ts", ".."),
        ("feature/deep/use.ts", "../"),
        ("feature/a/b/use.ts", "../.."),
    ],
)
def test_directory_imports_name_the_index(tmp_path: Path, user: str, specifier: str) -> None:
    _write(
        tmp_path,
        {
            "feature/index.ts": "export const N = 1\n",
            "feature.ts": "export const M = 2\n",  # a sibling of the folder, not what is named
            user: f"import {{ N }} from '{specifier}'\n",
        },
    )

    assert _importers(tmp_path, "feature/index.ts") == ["use.ts"]
    assert _importers(tmp_path, "feature.ts") == []


@pytest.mark.parametrize(
    "text",
    [
        "const a = await import('./core', { with: { type: 'json' } })\n",
        "const a = import(/* webpackChunkName: \"core\" */ './core')\n",
        "const a = import(\n  /* webpackPrefetch: true */\n  /* two */\n  './core',\n)\n",
        "const a = [import('./other'), import('./core')]\n",
        "const a = require('./other'), b = require('./core')\n",
        "import o from './other'; import c from './core'\n",
        "const x = 1; import './core'\n",
        "load(require(name)); require('./core')\n",
    ],
)
def test_calls_with_arguments_comments_and_neighbours(tmp_path: Path, text: str) -> None:
    _write(tmp_path, {"core.ts": "", "other.ts": "", "use.ts": text})

    assert _importers(tmp_path, "core.ts") == ["use.ts"]


def test_go_blast_radius_does_not_match_a_path_segment_by_its_whole_name(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_go")
    _write(
        tmp_path,
        {
            "go.mod": "module example.com/app\n",
            "pkg/my-util.go": "package pkg\n\nfunc f() {}\n",
            "main.go": 'package main\n\nimport "example.org/other/my-util"\n\nfunc main() {}\n',
        },
    )

    files = repo_map.build_symbol_blast_radius("f", tmp_path)["files"]

    assert [Path(name).name for name in files] == ["my-util.go"]


def test_a_target_the_scan_skips_still_has_importers(tmp_path: Path) -> None:
    # `dist/` is left out of the file map, but the file was asked for by name.
    _write(
        tmp_path,
        {"dist/index.js": "module.exports = 1\n", "tests/run.cjs": "require('../dist/index.js')\n"},
    )

    assert _importers(tmp_path, "dist/index.js") == ["run.cjs"]
