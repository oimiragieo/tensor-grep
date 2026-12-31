"""A Rust re-export (`pub use`, `pub(crate) use`) is an import like any other `use`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import (
    prepare_larger,
    prepare_service,
    repo_map,
    repo_map_lang_rust,
    repo_map_regex_fallback,
    repo_map_rust_modules,
    session_store,
    symbols_cache,
)
from tensor_grep.cli.main import app


def _crate(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root.resolve()


def _run(command: str, target: Path, *args: str) -> dict:
    result = CliRunner().invoke(app, [command, str(target), *args, "--json"])
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "statement",
    [
        "pub use a::x;",
        "pub(crate) use a::x;",
        "pub (super) use a::x;",
        "pub(in crate) use a::x;",
        "    pub use a::x;",
        "pub use a::{\n    x,\n    y,\n};",
        "pub(crate) use a::{\n    x, // why\n    y,\n};",
    ],
)
def test_imports_and_importers_see_a_reexport(tmp_path: Path, statement: str) -> None:
    root = _crate(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "demo"\n',
            "src/lib.rs": f"mod a;\n{statement}\n",
            "src/a.rs": "pub fn x() {}\npub fn y() {}\n",
        },
    )

    imports = _run("imports", root / "src" / "lib.rs")["imports"]
    importers = _run("importers", root / "src" / "a.rs", str(root))["importers"]

    assert {(entry["line"], Path(entry["resolved"]).name) for entry in imports} == {(2, "a.rs")}
    assert [(Path(edge["file"]).name, edge["line"]) for edge in importers] == [("lib.rs", 2)]


@pytest.mark.parametrize(
    "statement",
    [
        "use a::x;",
        "use serde::Serialize;",
        "use serde::{\n    Serialize,\n    Deserialize,\n};",
        "use crate::{a::x, b::y};",
        "use a::*;",
    ],
)
def test_both_extractors_read_pub_use_exactly_like_use(tmp_path: Path, statement: str) -> None:
    plain = tmp_path / "plain.rs"
    public = tmp_path / "public.rs"
    plain.write_text(f"{statement}\n", encoding="utf-8")
    public.write_text(f"pub(crate) {statement}\n", encoding="utf-8")

    assert repo_map._regex_imports_and_symbols(plain)[0]
    for read in (
        repo_map._rust_imports_with_lines,
        lambda path: repo_map._regex_imports_and_symbols(path)[0],
    ):
        assert read(public) == read(plain)


@pytest.mark.parametrize(
    "source",
    [
        "// pub use a::x;\n",
        "/// pub use a::x;\n",
        "/*\npub use a::x;\n*/\n",
        "/* old:\npub(crate) use a::{\n    x,\n};\n*/\n",
        'const S: &str = "\npub use a::x;\n";\n',
        'const R: &str = r#"\npub use a::x;\n"#;\n',
    ],
)
def test_a_reexport_inside_a_comment_or_string_is_not_an_import(
    tmp_path: Path, source: str
) -> None:
    path = tmp_path / "lib.rs"
    path.write_text(source, encoding="utf-8")

    assert repo_map._rust_imports_with_lines(path) == []
    assert repo_map._regex_imports_and_symbols(path)[0] == []


def test_importers_sees_a_reexport_inside_a_workspace_crate(tmp_path: Path) -> None:
    root = _crate(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["util"]\n',
            "util/Cargo.toml": '[package]\nname = "util"\n',
            "util/src/lib.rs": "mod inner;\npub use inner::helper;\n",
            "util/src/inner.rs": "pub fn helper() {}\n",
        },
    )

    payload = _run("importers", root / "util" / "src" / "inner.rs", str(root))

    assert [Path(edge["file"]).name for edge in payload["importers"]] == ["lib.rs"]


def _released_extractor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read Rust the way the release before this fix did: a `pub use` is not seen."""
    for module in (repo_map_lang_rust, repo_map_regex_fallback):
        monkeypatch.setattr(module, "_rust_strip_use_visibility", lambda lines: lines)
    monkeypatch.setattr(symbols_cache, "_EXTRACTOR_VERSION", 2)


def _reexport_crate(tmp_path: Path) -> Path:
    return _crate(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "demo"\n',
            "src/lib.rs": "mod a;\npub use a::x;\n",
            "src/a.rs": "pub fn x() {}\n",
        },
    )


def test_prepare_does_not_reuse_results_stored_before_the_extractor_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _reexport_crate(tmp_path)
    builds = []

    def capsule(warm_map: dict, meta: dict, warm_hit: bool) -> None:
        def build() -> dict:
            builds.append(1)
            return {
                "version": 1,
                "schema_version": 1,
                "routing_reason": "agent-context-capsule",
                "path": str(root),
                "query": "x",
                "primary_target": {},
                "confidence": {},
                "validation_plan": [],
            }

        prepare_larger.resolve_warm_prepare_capsule(
            input_path=str(root),
            query="x",
            max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
            rm=warm_map,
            cached_file_meta=meta,
            can_use_warm_cache=True,
            warm_hit=warm_hit,
            cache_dirty=False,
            deadline_monotonic=None,
            build_capsule_fn=build,
        )

    def stored_map() -> tuple:
        warm_map, _floors, meta, _dirty = prepare_service._load_warm_prepare_cache(
            str(root), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
        )
        return warm_map, meta

    with monkeypatch.context() as released:
        _released_extractor(released)
        released.setattr(prepare_service, "_PREPARE_CACHE_SCHEMA", 1)
        prepare_service._build_prepare_payload(path=str(root), query="x", claim=False)
        warm_map, meta = stored_map()
        assert warm_map is not None
        capsule(warm_map, meta, warm_hit=False)
        capsule(warm_map, meta, warm_hit=True)
    assert len(builds) == 1

    assert stored_map()[0] is None
    capsule(warm_map, meta, warm_hit=True)
    assert len(builds) == 2


def test_a_session_saved_before_the_extractor_changed_asks_for_a_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _reexport_crate(tmp_path)
    with monkeypatch.context() as released:
        _released_extractor(released)
        session_id = session_store.open_session(str(root)).session_id
    saved = session_store._session_payload_path(root, session_id)
    payload = json.loads(saved.read_text(encoding="utf-8"))
    payload.pop("extractor", None)  # releases before this one wrote no extractor version
    saved.write_text(json.dumps(payload), encoding="utf-8")

    monkeypatch.chdir(root)

    def session(*args: str) -> str:
        result = CliRunner().invoke(app, ["session", *args, "--json"])
        return result.stdout + result.stderr

    importers = ("importers", session_id, "src/a.rs")
    assert "tg session refresh" in session(*importers)
    held = session_store.get_session(session_id, ".")
    assert session_store._session_health_payload(session_id, held)["stale"] is True

    session("refresh", session_id, ".")

    edges = json.loads(session(*importers))["importers"]
    assert [Path(edge["file"]).name for edge in edges] == ["lib.rs"]


@pytest.mark.parametrize("opener", ["/*", 'r#"', '"'])
def test_an_unterminated_comment_or_string_is_read_in_one_pass(opener: str) -> None:
    # One match that reaches the end: no new scan to the end starts at each later opener.
    text = opener + ('\\"' if opener == '"' else f" {opener}\n") * 2000

    matches = list(repo_map_rust_modules._RUST_NON_CODE.finditer(text))

    assert [match.end() for match in matches] == [len(text)]
