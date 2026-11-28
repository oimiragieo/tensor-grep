"""Parity, tamper-resistance, and pruning telemetry tests for SWHForest AST pre-filter."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_TELEMETRY_RE = re.compile(
    r"\[swhforest\] total=(\d+) pruned=(\d+) evaluated=(\d+) "
    r"cache_hits=(\d+) cache_misses=(\d+) query_bits=0x([0-9a-fA-F]+)"
)


@pytest.fixture(scope="module")
def native_tg_binary() -> Path:
    exe_name = "tg.exe" if sys.platform == "win32" else "tg"
    repo_root = Path(__file__).resolve().parents[2]
    cargo_bin = shutil.which("cargo")
    cargo_target = os.environ.get("CARGO_TARGET_DIR")
    if cargo_bin is not None:
        proc = subprocess.run(
            [
                cargo_bin,
                "build",
                "--manifest-path",
                str(repo_root / "rust_core" / "Cargo.toml"),
                "--bin",
                "tg",
            ],
            cwd=repo_root,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"cargo build --bin tg failed:\n{proc.stderr}"

    candidates: list[Path] = []
    if cargo_target:
        candidates.append(Path(cargo_target) / "debug" / exe_name)
        candidates.append(Path(cargo_target) / "release" / exe_name)
    candidates.extend([
        repo_root / "rust_core" / "target" / "debug" / exe_name,
        repo_root / "rust_core" / "target" / "release" / exe_name,
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    pytest.fail("native tg binary not found in CARGO_TARGET_DIR or rust_core/target")


def _parse_telemetry(stderr: str) -> dict[str, int]:
    match = _TELEMETRY_RE.search(stderr)
    assert match is not None, f"missing [swhforest] telemetry in stderr={stderr!r}"
    return {
        "total": int(match.group(1)),
        "pruned": int(match.group(2)),
        "evaluated": int(match.group(3)),
        "cache_hits": int(match.group(4)),
        "cache_misses": int(match.group(5)),
        "query_bits": int(match.group(6), 16),
    }


def _run_tg(
    tg_bin: Path,
    args: list[str],
    *,
    cwd: Path | None = None,
    swhforest: bool,
    telemetry: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TG_SWHFOREST"] = "1" if swhforest else "0"
    env["TG_SWHFOREST_TELEMETRY"] = "1" if telemetry else "0"
    return subprocess.run(
        [str(tg_bin), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _match_set(payload: dict[str, object]) -> set[tuple[str, int, str]]:
    matches = payload.get("matches", [])
    assert isinstance(matches, list)
    return {
        (str(Path(m["file"]).resolve()), int(m["line"]), str(m["text"]))
        for m in matches
        if isinstance(m, dict)
    }


@pytest.mark.parametrize(
    ("lang", "pattern", "files"),
    [
        (
            "python",
            "def $F($$$ARGS): return $EXPR",
            {
                "match_a.py": "def alpha(x):\n    return x + 1\n",
                "match_b.py": "def beta(a, b):\n    return a * b\n",
                "decoy_dict.py": "SETTINGS = {'host': 'localhost', 'port': 8080}\n",
                "decoy_list.py": "ITEMS = [1, 2, 3, 4, 5]\n",
                "decoy_print.py": "print('hello world')\n",
            },
        ),
        (
            "javascript",
            "function $F($$$ARGS) { $$$BODY }",
            {
                "match_a.js": "function add(a, b) { return a + b; }\n",
                "decoy_a.js": "const cfg = { retries: 3, timeout: 100 };\n",
                "decoy_b.js": "const arr = [10, 20, 30];\n",
                "decoy_c.js": "export const VERSION = '1.0.0';\n",
            },
        ),
        (
            "typescript",
            "function $F($$$): $T { $$$BODY }",
            {
                "match_a.ts": "function greet(name: string): string { return name; }\n",
                "decoy_a.ts": "export interface Opts { retries: number; }\n",
                "decoy_b.ts": "export type Id = string | number;\n",
                "decoy_c.ts": "export const DEFAULT_PORT = 3000;\n",
            },
        ),
        (
            "rust",
            "fn $F($$$ARGS) { $$$BODY }",
            {
                "match_a.rs": "fn run_job(x: i32) { let _ = x; }\n",
                "decoy_a.rs": "pub struct Config { pub port: u16 }\n",
                "decoy_b.rs": "pub enum Mode { Fast, Safe }\n",
                "decoy_c.rs": "pub const MAX_ITEMS: usize = 64;\n",
            },
        ),
    ],
)
def test_swhforest_zero_false_negatives_and_pruning_across_languages(
    tmp_path: Path,
    native_tg_binary: Path,
    lang: str,
    pattern: str,
    files: dict[str, str],
) -> None:
    repo = tmp_path / f"repo_{lang}"
    (repo / ".git").mkdir(parents=True)
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")

    args = ["run", "--lang", lang, "--json", pattern, str(repo)]
    unpruned = _run_tg(native_tg_binary, args, swhforest=False)
    assert unpruned.returncode == 0, unpruned.stderr
    expected = _match_set(json.loads(unpruned.stdout))
    assert expected

    # Cold SWHForest run: builds .tg_cache/swhforest_v1 and preserves exact matches.
    cold = _run_tg(native_tg_binary, args, swhforest=True, telemetry=True)
    assert cold.returncode == 0, cold.stderr
    assert _match_set(json.loads(cold.stdout)) == expected
    cold_stats = _parse_telemetry(cold.stderr)
    assert cold_stats["total"] == len(files)
    assert cold_stats["cache_misses"] == len(files)
    assert cold_stats["cache_hits"] == 0
    assert cold_stats["query_bits"] != 0
    assert cold_stats["pruned"] >= 1
    assert cold_stats["evaluated"] == cold_stats["total"] - cold_stats["pruned"]

    # Cache artifact exists inside .tg_cache/swhforest_v1.
    swhf_dir = repo / ".tg_cache" / "swhforest_v1"
    assert swhf_dir.is_dir()
    assert list(swhf_dir.glob("*.swhf"))

    # Warm SWHForest run: 100% cache hits, 0 misses, identical match parity.
    warm = _run_tg(native_tg_binary, args, swhforest=True, telemetry=True)
    assert warm.returncode == 0, warm.stderr
    assert _match_set(json.loads(warm.stdout)) == expected
    warm_stats = _parse_telemetry(warm.stderr)
    assert warm_stats["cache_hits"] == len(files)
    assert warm_stats["cache_misses"] == 0
    assert warm_stats["pruned"] == cold_stats["pruned"]


def test_swhforest_wildcard_never_prunes_and_scan_invalidation_parity(
    tmp_path: Path, native_tg_binary: Path
) -> None:
    repo = tmp_path / "scan_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "rules").mkdir()
    (repo / "src").mkdir()

    (repo / "sgconfig.yml").write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n",
        encoding="utf-8",
    )
    (repo / "rules" / "find_calls.yml").write_text(
        "id: find-danger\nlanguage: python\nrule:\n  pattern: 'eval($$$ARGS)'\n",
        encoding="utf-8",
    )
    (repo / "src" / "bad.py").write_text("def f(x):\n    return eval(x)\n", encoding="utf-8")
    (repo / "src" / "clean_a.py").write_text("CONFIG = {'k': 1}\n", encoding="utf-8")
    (repo / "src" / "clean_b.py").write_text("NUMBERS = [1, 2, 3]\n", encoding="utf-8")

    # Pure wildcard pattern on tg run must yield query_bits == 0 and pruned == 0.
    wildcard_unpruned = _run_tg(
        native_tg_binary,
        ["run", "--lang", "python", "--json", "$EXPR", str(repo / "src")],
        swhforest=False,
    )
    wildcard_pruned = _run_tg(
        native_tg_binary,
        ["run", "--lang", "python", "--json", "$EXPR", str(repo / "src")],
        swhforest=True,
        telemetry=True,
    )
    assert wildcard_pruned.returncode == wildcard_unpruned.returncode
    assert _match_set(json.loads(wildcard_pruned.stdout)) == _match_set(
        json.loads(wildcard_unpruned.stdout)
    )
    wildcard_stats = _parse_telemetry(wildcard_pruned.stderr)
    assert wildcard_stats["query_bits"] == 0
    assert wildcard_stats["pruned"] == 0

    # Call pattern with metavariable callee still prunes non-call files with zero false negatives.
    call_unpruned = _run_tg(
        native_tg_binary,
        ["run", "--lang", "python", "--json", "$F($$$ARGS)", str(repo / "src")],
        swhforest=False,
    )
    call_pruned = _run_tg(
        native_tg_binary,
        ["run", "--lang", "python", "--json", "$F($$$ARGS)", str(repo / "src")],
        swhforest=True,
        telemetry=True,
    )
    assert call_pruned.returncode == call_unpruned.returncode == 0
    assert _match_set(json.loads(call_pruned.stdout)) == _match_set(
        json.loads(call_unpruned.stdout)
    )
    call_stats = _parse_telemetry(call_pruned.stderr)
    assert call_stats["query_bits"] != 0
    assert call_stats["pruned"] >= 2

    # tg scan parity before and after editing a previously pruned file.
    scan_unpruned = _run_tg(
        native_tg_binary,
        ["scan", "--config", str(repo / "sgconfig.yml")],
        cwd=repo,
        swhforest=False,
    )
    scan_pruned = _run_tg(
        native_tg_binary,
        ["scan", "--config", str(repo / "sgconfig.yml")],
        cwd=repo,
        swhforest=True,
        telemetry=True,
    )
    assert scan_pruned.returncode == scan_unpruned.returncode == 0
    assert "[scan] rule=find-danger lang=python matches=1 files=1" in scan_pruned.stdout
    scan_stats = _parse_telemetry(scan_pruned.stderr)
    assert scan_stats["pruned"] >= 1

    # Edit clean_a.py to contain eval(...) -> cache invalidates and picks up new match.
    time.sleep(0.03)
    (repo / "src" / "clean_a.py").write_text("out = eval('1 + 1')\n", encoding="utf-8")
    scan_after_edit = _run_tg(
        native_tg_binary,
        ["scan", "--config", str(repo / "sgconfig.yml")],
        cwd=repo,
        swhforest=True,
        telemetry=True,
    )
    assert scan_after_edit.returncode == 0
    assert "[scan] rule=find-danger lang=python matches=2 files=2" in scan_after_edit.stdout
    edit_stats = _parse_telemetry(scan_after_edit.stderr)
    assert edit_stats["cache_misses"] >= 1


def test_swhforest_tampered_cache_fails_open_and_detects_same_size_restored_mtime_edit(
    tmp_path: Path, native_tg_binary: Path
) -> None:
    repo = tmp_path / "tamper_repo"
    (repo / ".git").mkdir(parents=True)
    target = repo / "mod.py"
    decoy = repo / "decoy.py"
    original = "val = 1234567890 + 999\n"
    edited = "def f(x): return x + 1\n"
    assert len(original) == len(edited)
    target.write_text(original, encoding="utf-8")
    decoy.write_text("ITEMS = [1, 2, 3]\n", encoding="utf-8")
    orig_st = target.stat()

    args = ["run", "--lang", "python", "--json", "def $F($$$ARGS): return $EXPR", str(repo)]
    cold = _run_tg(native_tg_binary, args, swhforest=True, telemetry=True)
    assert cold.returncode == 1  # no matches yet
    cold_stats = _parse_telemetry(cold.stderr)
    assert cold_stats["cache_misses"] == 2

    swhf_files = list((repo / ".tg_cache" / "swhforest_v1").glob("*.swhf"))
    assert len(swhf_files) == 1
    cache_file = swhf_files[0]

    # Tamper the .swhf file -> must fail open (0 cache hits, rebuilds valid cache).
    raw = bytearray(cache_file.read_bytes())
    raw[-1] ^= 0xFF
    cache_file.write_bytes(bytes(raw))

    tampered = _run_tg(native_tg_binary, args, swhforest=True, telemetry=True)
    assert tampered.returncode == 1
    tampered_stats = _parse_telemetry(tampered.stderr)
    assert tampered_stats["cache_hits"] == 0
    assert tampered_stats["cache_misses"] == 2

    # Same-size overwrite with restored mtime_ns -> NTFS ChangeTime / POSIX ctime catches it!
    time.sleep(0.03)
    target.write_text(edited, encoding="utf-8")
    os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    after_edit = _run_tg(native_tg_binary, args, swhforest=True, telemetry=True)
    assert after_edit.returncode == 0, after_edit.stderr
    matches = _match_set(json.loads(after_edit.stdout))
    assert matches == {(str(target.resolve()), 1, "def f(x): return x + 1")}
    after_stats = _parse_telemetry(after_edit.stderr)
    assert after_stats["cache_misses"] >= 1


def test_swhforest_nested_metavariable_and_comment_parity(
    tmp_path: Path, native_tg_binary: Path
) -> None:
    repo = tmp_path / "nested_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "nested.py").write_text(
        "def wrap(client):\n    return client.fetch('https://example.com', timeout=5)\n",
        encoding="utf-8",
    )
    (repo / "commented.py").write_text(
        "def run(x):\n    # inline note\n    return (x + 1) * 2\n",
        encoding="utf-8",
    )
    (repo / "plain.py").write_text("DATA = {'a': 1}\n", encoding="utf-8")

    for pattern in ["$OBJ.$METHOD($$$ARGS)", "($A + $B) * $C"]:
        unpruned = _run_tg(
            native_tg_binary,
            ["run", "--lang", "python", "--json", pattern, str(repo)],
            swhforest=False,
        )
        pruned = _run_tg(
            native_tg_binary,
            ["run", "--lang", "python", "--json", pattern, str(repo)],
            swhforest=True,
            telemetry=True,
        )
        assert pruned.returncode == unpruned.returncode == 0
        assert _match_set(json.loads(pruned.stdout)) == _match_set(json.loads(unpruned.stdout))
        stats = _parse_telemetry(pruned.stderr)
        assert stats["query_bits"] != 0
