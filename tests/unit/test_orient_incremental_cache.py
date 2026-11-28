"""Unit tests for warm `tg orient` incremental Merkle-verified cache reuse."""

from __future__ import annotations

import json
import os
from pathlib import Path

from tensor_grep.cli import orient_capsule, prepare_service, repo_map
from tensor_grep.cli.unified_cache import load_unified_manifest


def _make_orient_repo(root: Path) -> tuple[Path, Path, Path, Path, Path, Path]:
    (root / ".git").mkdir()
    src = root / "src"
    src.mkdir()
    hub = src / "hub.py"
    auth = src / "auth.py"
    billing = src / "billing.py"
    cli = src / "main.py"
    util = src / "util.py"
    extra = src / "extra.py"

    hub.write_text(
        "def core_a():\n    return 1\n\ndef core_b():\n    return 2\n",
        encoding="utf-8",
    )
    auth.write_text(
        "from src.hub import core_a\n\ndef verify():\n    return core_a()\n",
        encoding="utf-8",
    )
    billing.write_text(
        "from src.hub import core_a\nfrom src.auth import verify\n\n"
        "def charge():\n    return verify() + core_a()\n",
        encoding="utf-8",
    )
    cli.write_text(
        "from src.hub import core_b\nfrom src.billing import charge\n\n"
        "def main():\n    return charge() + core_b()\n",
        encoding="utf-8",
    )
    util.write_text(
        "from src.hub import core_a\n\ndef fmt():\n    return str(core_a())\n",
        encoding="utf-8",
    )
    extra.write_text(
        "def standby():\n    return 0\n",
        encoding="utf-8",
    )
    return hub, auth, billing, cli, util, extra


def test_warm_orient_reuses_cache_and_matches_cold_top5_central_files(
    tmp_path: Path, monkeypatch
) -> None:
    """Warm orient skips build_repo_map and AST parsing and matches cold top-5 central_files."""
    _make_orient_repo(tmp_path)

    cold = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert len(cold["central_files"]) == 5
    assert (tmp_path / orient_capsule._ORIENT_CACHE_REL_PATH).is_file()
    manifest = load_unified_manifest(tmp_path)
    assert manifest is not None
    assert manifest["views"]["orient_v1"]["ready"] is True

    build_calls = 0
    parse_calls: list[str] = []
    orig_build = repo_map.build_repo_map
    orig_parse = repo_map._imports_and_symbols_for_path

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    def spy_parse(path: Path, *args, **kwargs):
        parse_calls.append(str(path))
        return orig_parse(path, *args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", spy_build)
    monkeypatch.setattr(repo_map, "_imports_and_symbols_for_path", spy_parse)

    warm = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_calls == 0
    assert parse_calls == []
    assert warm["central_files"][:5] == cold["central_files"][:5]
    assert warm["entry_points"] == cold["entry_points"]
    assert warm["symbol_map"] == cold["symbol_map"]


def test_warm_orient_reuses_non_lazy_prepare_cache(tmp_path: Path, monkeypatch) -> None:
    """When prepare populates a complete non-lazy prepare_v1 cache, orient reuses it directly."""
    _make_orient_repo(tmp_path)
    prepare_service._build_prepare_payload(path=str(tmp_path), query="core_a", claim=False)
    assert not (tmp_path / orient_capsule._ORIENT_CACHE_REL_PATH).exists()

    build_calls = 0
    parse_calls: list[str] = []
    orig_build = repo_map.build_repo_map
    orig_parse = repo_map._imports_and_symbols_for_path

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    def spy_parse(path: Path, *args, **kwargs):
        parse_calls.append(str(path))
        return orig_parse(path, *args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", spy_build)
    monkeypatch.setattr(repo_map, "_imports_and_symbols_for_path", spy_parse)

    warm = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_calls == 0
    assert parse_calls == []
    assert len(warm["central_files"]) == 5
    assert warm["central_files"][0]["file"].endswith("hub.py")


def test_warm_orient_invalidates_only_modified_file_and_falls_back_on_tamper(
    tmp_path: Path, monkeypatch
) -> None:
    """Editing one file re-parses only that file; tampering cache falls back to build_repo_map."""
    _hub, _auth, _billing, _cli, _util, extra = _make_orient_repo(tmp_path)
    cold = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert len(cold["central_files"]) == 5

    build_calls = 0
    parse_calls: list[str] = []
    orig_build = repo_map.build_repo_map
    orig_parse = repo_map._imports_and_symbols_for_path

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    def spy_parse(path: Path, *args, **kwargs):
        parse_calls.append(str(path))
        return orig_parse(path, *args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", spy_build)
    monkeypatch.setattr(repo_map, "_imports_and_symbols_for_path", spy_parse)

    # Modify only extra.py to add many symbols and imports, bumping mtime_ns.
    extra.write_text(
        "from src.hub import core_a\nfrom src.auth import verify\nfrom src.billing import charge\n"
        + "\n".join(f"def extra_fn_{i}():\n    return {i}\n" for i in range(30)),
        encoding="utf-8",
    )
    st = extra.stat()
    os.utime(extra, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    updated = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_calls == 0
    assert len(parse_calls) == 1
    assert Path(parse_calls[0]).name == "extra.py"
    assert any(cf["file"].endswith("extra.py") for cf in updated["central_files"][:5])

    # Tamper with orient_v1 cache -> clean fallback to full build_repo_map
    cache_file = tmp_path / orient_capsule._ORIENT_CACHE_REL_PATH
    envelope = json.loads(cache_file.read_text(encoding="utf-8"))
    envelope["mac"] = "0" * 64
    cache_file.write_text(json.dumps(envelope), encoding="utf-8")

    build_calls = 0
    parse_calls.clear()
    rebuilt = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_calls == 1
    assert rebuilt["central_files"][:5] == updated["central_files"][:5]


def test_warm_orient_capsule_cache_hit_and_parameter_mismatch_miss(
    tmp_path: Path, monkeypatch
) -> None:
    """Orient capsules_v1 hits on matching parameters and misses on any parameter mismatch."""
    _make_orient_repo(tmp_path)

    build_from_map_calls = 0
    orig_from_map = orient_capsule.build_orient_capsule_from_map

    def spy_from_map(*args, **kwargs):
        nonlocal build_from_map_calls
        build_from_map_calls += 1
        return orig_from_map(*args, **kwargs)

    monkeypatch.setattr(orient_capsule, "build_orient_capsule_from_map", spy_from_map)

    c1 = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_from_map_calls == 1

    # Identical parameters hit capsules_v1 without rebuilding capsule
    c2 = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_from_map_calls == 1
    assert c2["central_files"] == c1["central_files"]

    # Parameter mismatches (max_central_files, max_tokens, auto_deweight, ignore) miss & rebuild
    c3 = orient_capsule.build_orient_capsule(tmp_path, max_central_files=2, max_tokens=500)
    assert build_from_map_calls == 2
    assert len(c3["central_files"]) == 2

    c4 = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=150)
    assert build_from_map_calls == 3
    assert c4["token_budget_label"].endswith("snippet budget 150")

    c5 = orient_capsule.build_orient_capsule(
        tmp_path, max_central_files=5, max_tokens=500, auto_deweight=False
    )
    assert build_from_map_calls == 4
    assert c5["auto_deweight"] is False

    # Original parameter set still hits cached entry
    c6 = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_from_map_calls == 4
    assert c6["central_files"] == c1["central_files"]


def test_orient_and_prepare_reject_cross_view_capsule_replay(tmp_path: Path, monkeypatch) -> None:
    """Copying prepare_v1/capsules_v1.json into orient_v1 (or vice versa) fails HMAC/view check."""
    _make_orient_repo(tmp_path)

    # Two prepare runs (cold populates repo_map_cache, warm populates prepare_v1/capsules_v1.json)
    prepare_service._build_prepare_payload(path=str(tmp_path), query="core_a", claim=False)
    prepare_service._build_prepare_payload(path=str(tmp_path), query="core_a", claim=False)
    orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)

    prepare_capsules = tmp_path / ".tg_cache" / "prepare_v1" / "capsules_v1.json"
    orient_capsules = tmp_path / ".tg_cache" / "orient_v1" / "capsules_v1.json"
    assert prepare_capsules.is_file()
    assert orient_capsules.is_file()

    # Cross-view replay: overwrite orient_v1 capsules with prepare_v1's validly signed envelope
    orient_bytes = orient_capsules.read_bytes()
    orient_capsules.write_bytes(prepare_capsules.read_bytes())

    build_from_map_calls = 0
    orig_from_map = orient_capsule.build_orient_capsule_from_map

    def spy_from_map(*args, **kwargs):
        nonlocal build_from_map_calls
        build_from_map_calls += 1
        return orig_from_map(*args, **kwargs)

    monkeypatch.setattr(orient_capsule, "build_orient_capsule_from_map", spy_from_map)

    rebuilt = orient_capsule.build_orient_capsule(tmp_path, max_central_files=5, max_tokens=500)
    assert build_from_map_calls == 1
    assert rebuilt["routing_reason"] == "orient"

    # Reverse cross-view replay: overwrite prepare_v1 capsules with orient_v1's validly signed envelope
    from tensor_grep.cli import agent_capsule

    prepare_capsules.write_bytes(orient_bytes)
    prep_builds = 0
    orig_agent_from_map = agent_capsule.build_agent_capsule_from_map

    def spy_agent_from_map(*args, **kwargs):
        nonlocal prep_builds
        prep_builds += 1
        return orig_agent_from_map(*args, **kwargs)

    monkeypatch.setattr(agent_capsule, "build_agent_capsule_from_map", spy_agent_from_map)
    rebuilt_prep = prepare_service._build_prepare_payload(
        path=str(tmp_path), query="core_a", claim=False
    )
    assert prep_builds == 1
    assert rebuilt_prep["query"] == "core_a"


def test_warm_orient_detects_same_size_restored_mtime_edit_without_monkeypatch(
    tmp_path: Path,
) -> None:
    """Same-size edit with restored mtime_ns invalidates orient cache + capsules_v1 on NTFS/POSIX."""
    _hub, _auth, _billing, _cli, _util, extra = _make_orient_repo(tmp_path)
    orig_text = "def standby_alpha():\n    return 0\n"
    new_text = "def standby_omega():\n    return 9\n"
    assert len(orig_text) == len(new_text)
    extra.write_text(orig_text, encoding="utf-8")
    orig_st = extra.stat()

    cold = orient_capsule.build_orient_capsule(tmp_path, max_central_files=6, max_tokens=500)
    assert any(s["name"] == "standby_alpha" for syms in cold["symbol_map"].values() for s in syms)

    extra.write_text(new_text, encoding="utf-8")
    os.utime(extra, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    updated = orient_capsule.build_orient_capsule(tmp_path, max_central_files=6, max_tokens=500)
    assert any(
        s["name"] == "standby_omega" for syms in updated["symbol_map"].values() for s in syms
    )
    assert not any(
        s["name"] == "standby_alpha" for syms in updated["symbol_map"].values() for s in syms
    )
