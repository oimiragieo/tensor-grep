"""MCP ruleset listing and ruleset-scan contracts."""

import asyncio
import hashlib
import json
import threading
from pathlib import Path

import pytest


def test_tg_rulesets_returns_builtin_ruleset_metadata():
    from tensor_grep.cli import mcp_server

    payload = json.loads(mcp_server.tg_rulesets())
    assert payload["routing_reason"] == "builtin-rulesets"
    rulesets = {ruleset["name"]: ruleset for ruleset in payload["rulesets"]}
    assert set(rulesets) == {
        "auth-safe",
        "crypto-safe",
        "deserialization-safe",
        "secrets-basic",
        "subprocess-safe",
        "tls-safe",
    }
    assert rulesets["auth-safe"]["category"] == "security"
    assert "python" in rulesets["auth-safe"]["languages"]


def test_tg_ruleset_scan_returns_structured_findings(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")
    Path("b.py").write_text("ok\n", encoding="utf-8")

    payload = json.loads(mcp_server.tg_ruleset_scan("crypto-safe", path=".", language="python"))

    assert payload["routing_reason"] == "builtin-ruleset-scan"
    assert payload["ruleset"] == "crypto-safe"
    assert payload["rule_count"] == 2
    assert payload["matched_rules"] == 1
    assert payload["total_matches"] == 1
    assert payload["findings"][0]["rule_id"] == "python-hashlib-md5"
    assert payload["findings"][0]["severity"] == "high"
    assert "hashlib.md5" in payload["findings"][0]["message"]
    assert (
        payload["findings"][0]["fingerprint"]
        == hashlib.sha256(
            json.dumps(
                {
                    "rule_id": "python-hashlib-md5",
                    "language": "python",
                    "files": ["a.py"],
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
    )
    assert payload["findings"][0]["files"] == ["a.py"]
    assert payload["findings"][0]["evidence"] == [{"file": "a.py", "match_count": 1}]


# audit #95 Part 2 [SEC]: `inline_rules` on tg_ruleset_scan -- the `--inline-rules` CLI source
# (a string of ast-grep rule YAML, ZERO file I/O), mirrored via _load_inline_rule_specs (never
# reimplemented). `ruleset` becomes optional; exactly one of ruleset/inline_rules is required.


def test_tg_ruleset_scan_supports_inline_rules(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("print($A)\n", encoding="utf-8")
    Path("b.py").write_text("ok\n", encoding="utf-8")

    inline_rules = "\n".join([
        "id: no-print",
        "language: python",
        "rule:",
        "  pattern: print($A)",
    ])

    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules=inline_rules, path="."))

    assert payload["routing_reason"] == "ast-inline-rules-scan"
    assert payload["config_path"] == "inline-rules"
    assert payload["ruleset"] is None
    assert payload["rule_count"] == 1
    assert payload["matched_rules"] == 1
    assert payload["findings"][0]["rule_id"] == "no-print"
    assert payload["findings"][0]["files"] == ["a.py"]


def test_tg_ruleset_scan_inline_rules_preserves_severity_and_message(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("print($A)\n", encoding="utf-8")

    inline_rules = "\n".join([
        "id: no-print",
        "language: python",
        "severity: warning",
        "message: Avoid print in library code.",
        "rule:",
        "  pattern: print($A)",
    ])

    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules=inline_rules, path="."))

    finding = payload["findings"][0]
    assert finding["rule_id"] == "no-print"
    assert finding["severity"] == "warning"
    assert finding["message"] == "Avoid print in library code."


def test_tg_ruleset_scan_ruleset_and_inline_rules_are_mutually_exclusive(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            ruleset="crypto-safe",
            inline_rules="id: x\nrule:\n  pattern: y\n",
            path=".",
        )
    )

    assert payload["error"]["code"] == "invalid_input"
    assert "mutually exclusive" in payload["error"]["message"]


def test_tg_ruleset_scan_requires_ruleset_or_inline_rules(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    payload = json.loads(mcp_server.tg_ruleset_scan(path="."))

    assert payload["error"]["code"] == "invalid_input"
    assert "one of ruleset or inline_rules" in payload["error"]["message"].lower()


def test_tg_ruleset_scan_inline_rules_invalid_yaml_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules="id: broken\nrule: [", path="."))

    assert payload["error"]["code"] == "invalid_input"
    assert "YAML" in payload["error"]["message"]
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_inline_rules_no_valid_rules_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    # Valid YAML, but no `rule.pattern`/`pattern` field anywhere -- _load_inline_rule_specs
    # extracts zero specs from this document.
    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules="id: no-pattern-here\n", path="."))

    assert payload["error"]["code"] == "invalid_input"
    assert "no valid inline rules" in payload["error"]["message"].lower()


def test_tg_ruleset_scan_inline_rules_unsupported_language_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    inline_rules = "\n".join([
        "id: unsupported-language",
        "language: Dart",
        "rule:",
        "  pattern: print($A)",
    ])

    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules=inline_rules, path="."))

    assert payload["error"]["code"] == "invalid_input"
    assert "Unsupported AST language Dart" in payload["error"]["message"]
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_inline_rules_honors_explicit_language_override(monkeypatch, tmp_path):
    """The `inferred_language = normalize_ast_language(language) if language else
    str(rules[0]["language"]) else` branch only runs when the caller passes `language=`
    explicitly (the rule's OWN embedded `language:` field, and the no-override default, take
    a different path entirely) -- exercise it directly so a regression there (e.g. a missing
    normalize_ast_language import) is actually caught."""
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("print($A)\n", encoding="utf-8")

    # No `language:` field on the rule itself -- the explicit `language=` override must supply
    # it via the `if language:` branch, not the rule's own per-document field.
    inline_rules = "id: no-print\nrule:\n  pattern: print($A)\n"

    payload = json.loads(
        mcp_server.tg_ruleset_scan(inline_rules=inline_rules, path=".", language="python")
    )

    assert payload["language"] == "python"
    assert payload["findings"][0]["rule_id"] == "no-print"


def test_tg_ruleset_scan_inline_rules_rejects_oversized_input(tmp_path, monkeypatch):
    """[SEC] YAML expansion-bomb DoS -- DEFENSE-IN-DEPTH layer 1 (the length cap). Bounding the
    raw string length before it reaches the YAML loader is a cheap, unconditional guard --
    verify the tool actually enforces the cap (not merely documents it) and that the rejection
    happens BEFORE any YAML parsing (a bomb payload well past the cap must still be refused
    fast, not hang trying to parse it). NOTE: the length cap ALONE does NOT stop the bomb -- an
    aliased payload detonates by depth ~9 while the cap admits depth ~1000, so the real fix is
    the loader-level alias rejection; see test_tg_ruleset_scan_inline_rules_rejects_yaml_alias_bomb
    ."""
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    oversized = "a" * (mcp_server._MAX_INLINE_RULES_CHARS + 1)

    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules=oversized, path="."))

    assert payload["error"]["code"] == "invalid_input"
    assert "exceeds" in payload["error"]["message"].lower()
    assert str(mcp_server._MAX_INLINE_RULES_CHARS) in payload["error"]["message"]


def test_tg_ruleset_scan_inline_rules_rejects_yaml_alias_bomb(tmp_path, monkeypatch):
    """[SEC] YAML alias-expansion DoS (billion-laughs) -- audit #95 Part-2 review BLOCK.

    SafeLoader SHARES alias nodes, so the load itself is linear -- but the downstream ``str()``
    coercions on ``id``/``severity``/``message`` in ``_load_inline_rule_specs`` deep-walk that
    shared graph and expand it ~9^depth. A sub-64 KiB nested-alias payload therefore detonates by
    depth ~9 (the gate proved a 469-byte payload hung >15s), completely under the length cap
    (which admits depth ~1000). The fix rejects YAML aliases at the loader level
    (``_NoAliasSafeLoader.compose_node`` raises on the first ``AliasEvent``, before any expansion),
    so the bomb is refused as ``invalid_input`` fast.

    Kept SHALLOW (depth 5) on purpose: the fix rejects at the FIRST alias regardless of depth, so
    shallow still proves it, and if the loader-level rejection ever regresses this test FAILS FAST
    on the assertion (the scan returns a non-``invalid_input`` result) instead of OOM/hanging the
    suite. A watchdog thread is the belt-and-suspenders anti-hang guard (anti-hang-test-protocol).
    """
    import threading

    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)

    # Nested YAML aliases -- the billion-laughs vector. a0 is the anchored seed; each level
    # aliases the previous 9x. WELL under _MAX_INLINE_RULES_CHARS, so ONLY the _NoAliasSafeLoader
    # alias rejection -- not the length bound -- can stop it. The `severity: *a4` reaches the
    # str()-coercion detonation point.
    lines = ['a0: &a0 ["lol", "lol", "lol", "lol", "lol", "lol", "lol", "lol", "lol"]']
    for depth in range(1, 5):
        refs = ", ".join([f"*a{depth - 1}"] * 9)
        lines.append(f"a{depth}: &a{depth} [{refs}]")
    lines += ["rules:", '  - pattern: "print($X)"', "    severity: *a4"]
    bomb = "\n".join(lines)
    assert len(bomb) < mcp_server._MAX_INLINE_RULES_CHARS, (
        "payload must be sub-cap to test the loader, not the length bound"
    )

    result: dict[str, str] = {}

    def _run() -> None:
        result["payload"] = mcp_server.tg_ruleset_scan(inline_rules=bomb, path=".")

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=15.0)
    assert not worker.is_alive(), (
        "tg_ruleset_scan HUNG on a sub-64 KiB YAML alias bomb -- the _NoAliasSafeLoader alias "
        "rejection regressed; the _MAX_INLINE_RULES_CHARS length cap alone does NOT stop this DoS."
    )

    payload = json.loads(result["payload"])
    assert payload.get("error", {}).get("code") == "invalid_input", (
        f"alias bomb must be refused as invalid_input (loader-level alias rejection); got: {payload}"
    )
    assert "YAML" in payload["error"]["message"]
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_inline_rules_rejects_deep_nested_yaml(tmp_path, monkeypatch):
    """[SEC] Deep-nested ALIAS-FREE YAML DoS residual -- audit #95 Part-2 re-gate BLOCK.

    A ~40 KB payload of 20000 nested flow-sequences (`"["*20000 + "]"*20000`) is UNDER the 64 KiB
    length cap and has NO aliases, so `_NoAliasSafeLoader` cannot reject it -- but it recurses the
    YAML parser/composer past the interpreter's recursion limit. The pure-Python SafeLoader raises
    a CATCHABLE `RecursionError` (the old CSafeLoader hard-crashed the whole process, exit
    0xC00000FD); the fix catches `RecursionError` at the load site so this path also fails closed
    as a structured `invalid_input` instead of escaping as a raw traceback (the tool's fail-closed
    contract). Fast (<1s, O(input) memory, process survives). On revert the assertion fails (or the
    call raises) fast -- never hangs (anti-hang-test-protocol)."""
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)

    deep = "rules:\n  - pattern: " + ("[" * 20000) + ("]" * 20000) + '\n    severity: "s"\n'
    assert len(deep) < mcp_server._MAX_INLINE_RULES_CHARS, (
        "payload must be sub-cap to test the loader, not the length bound"
    )

    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules=deep, path="."))

    assert payload.get("error", {}).get("code") == "invalid_input", (
        f"deep-nested YAML must fail closed as invalid_input, not a raw traceback; got: {payload}"
    )
    assert "YAML" in payload["error"]["message"]
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_inline_rules_rejects_excessive_rule_count(tmp_path, monkeypatch):
    """[SEC] Unbounded scan fan-out DoS -- audit #95 Part-2 re-gate. Each inline rule is a SEPARATE
    ast-grep pass (~40 ms/rule), so a payload UNDER the 64 KiB length cap can still drive a
    multi-minute scan (~1000 rules -> a >40s hang). The rule COUNT cap (_MAX_INLINE_RULES) is the
    binding bound; a payload exceeding it must be refused fast as invalid_input, BEFORE any scan
    (no ast-grep is invoked -- the count check precedes _run_ast_scan_payload)."""
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)

    # _MAX_INLINE_RULES + 1 valid rules, well under the 64 KiB length cap.
    n = mcp_server._MAX_INLINE_RULES + 1
    rules_yaml = "rules:\n" + "".join(
        f"  - id: r{i}\n    pattern: print($A{i})\n" for i in range(n)
    )
    assert len(rules_yaml) < mcp_server._MAX_INLINE_RULES_CHARS

    payload = json.loads(
        mcp_server.tg_ruleset_scan(inline_rules=rules_yaml, path=".", language="python")
    )

    assert payload["error"]["code"] == "invalid_input"
    assert str(n) in payload["error"]["message"]
    assert str(mcp_server._MAX_INLINE_RULES) in payload["error"]["message"]


def test_tg_ruleset_scan_backend_execution_error_fails_closed(tmp_path, monkeypatch):
    """[SEC] Backend Fail-Closed Contract -- audit #95 Part-2 re-gate. A runtime backend fault
    (BackendExecutionError, a RuntimeError -- e.g. ast-grep failing on an over-long pattern,
    WinError 206) was escaping tg_ruleset_scan's `except (BroadScanRefusedError, ValueError)` as a
    RAW TRACEBACK on a valid payload. It must surface as a structured backend_error instead."""
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)

    def _boom(*args, **kwargs):
        raise BackendExecutionError("ast-grep failed: [WinError 206] the filename is too long")

    monkeypatch.setattr(mcp_server, "_run_ast_scan_payload", _boom)

    inline_rules = "rules:\n  - id: x\n    pattern: print($A)\n"
    payload = json.loads(
        mcp_server.tg_ruleset_scan(inline_rules=inline_rules, path=".", language="python")
    )

    assert payload["error"]["code"] == "backend_error"
    assert "backend failed" in payload["error"]["message"].lower()
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_configuration_error_fails_closed(tmp_path, monkeypatch):
    """[SEC] round-4 gate: ast-grep is NOT a declared dependency, so on a DEFAULT
    `pip install tensor-grep` a trivial one-line inline rule reaches
    _select_ast_backend_for_pattern, which raises ConfigurationError (a RuntimeError, NOT a
    ValueError/BackendExecutionError). That escaped tg_ruleset_scan as a RAW TRACEBACK on the
    common default-install path. Must fail closed as a structured 'unavailable'."""
    from tensor_grep.cli import mcp_server
    from tensor_grep.core.pipeline import ConfigurationError

    monkeypatch.chdir(tmp_path)

    def _boom(*a, **k):
        raise ConfigurationError("ast-grep binary not found on PATH; install ast-grep")

    monkeypatch.setattr(mcp_server, "_run_ast_scan_payload", _boom)

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            inline_rules="rules:\n  - id: x\n    pattern: print($A)\n", path=".", language="python"
        )
    )

    assert payload["error"]["code"] == "unavailable"
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_baseline_io_error_fails_closed(tmp_path, monkeypatch):
    """[SEC] round-4 gate: an unreadable caller-supplied baseline/suppressions path (e.g. a
    directory) makes _load_ruleset_baseline's read_text raise OSError/IsADirectoryError (NOT a
    ValueError). That escaped as a RAW TRACEBACK. Must fail closed structured, never a traceback."""
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)

    def _boom(*a, **k):
        raise IsADirectoryError("[Errno 21] Is a directory: 'baseline'")

    monkeypatch.setattr(mcp_server, "_run_ast_scan_payload", _boom)

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            inline_rules="rules:\n  - id: x\n    pattern: print($A)\n", path=".", language="python"
        )
    )

    assert payload["error"]["code"] == "invalid_input"
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_inline_rules_bad_language_override_fails_closed(tmp_path, monkeypatch):
    """[SEC] round-5 gate: a rule carrying its OWN valid `language:` short-circuits the loader's
    guarded default_language normalization, so an unsupported top-level `language=` override reaches
    normalize_ast_language (mcp_server.py:2008) UNGUARDED -- it was a raw ValueError traceback on a
    valid-but-bogus payload. Must fail closed as structured invalid_input. (The control -- a rule
    that OMITS its own language -- was already caught by the loader; this is the short-circuit gap.)
    """
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)

    # rule sets language=python (so the loader succeeds) + a bogus top-level override reaches 2008.
    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            inline_rules="rules:\n  - id: x\n    language: python\n    pattern: print($A)\n",
            path=".",
            language="zzznotalang",
        )
    )

    assert payload["error"]["code"] == "invalid_input"
    assert "Unsupported AST language" in payload["error"]["message"]
    assert "Traceback" not in payload["error"]["message"]


def test_tg_ruleset_scan_inline_rules_at_length_boundary_still_parses(monkeypatch, tmp_path):
    """Boundary correctness for the length bound: a payload AT the cap must still reach the
    parser (not be off-by-one refused) and behave exactly like any other invalid-but-in-budget
    input -- i.e. still get the ordinary 'no valid inline rules' error, not the length error."""
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    at_cap = "#" + "a" * (mcp_server._MAX_INLINE_RULES_CHARS - 1)
    assert len(at_cap) == mcp_server._MAX_INLINE_RULES_CHARS

    payload = json.loads(mcp_server.tg_ruleset_scan(inline_rules=at_cap, path="."))

    assert payload["error"]["code"] == "invalid_input"
    assert "exceeds" not in payload["error"]["message"].lower()


def test_tg_ruleset_scan_inline_rules_confines_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    try:
        payload = json.loads(
            mcp_server.tg_ruleset_scan(
                inline_rules="id: x\nrule:\n  pattern: y\n", path=str(outside)
            )
        )
        assert payload["error"]["code"] == "invalid_input"
        assert "must stay within" in payload["error"]["message"]
    finally:
        outside.rmdir()


def test_tg_ruleset_scan_refuses_direct_temp_root_before_walking(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _ExplodingAstScanner

    temp_root = tmp_path / "Temp"
    temp_root.mkdir()
    (temp_root / "a.py").write_text("API_KEY = 'secret'\n", encoding="utf-8")
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _ExplodingAstScanner)

    payload = json.loads(
        mcp_server.tg_ruleset_scan("secrets-basic", path=str(temp_root), language="python")
    )

    assert payload["routing_reason"] == "builtin-ruleset-scan"
    assert payload["error"]["code"] == "broad_scan_refused"
    assert "broad AST scan refused" in payload["error"]["message"]
    assert "--allow-broad-generated-scan" in payload["error"]["message"]


def test_tg_ruleset_scan_can_emit_evidence_snippets(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")
    Path("b.py").write_text("ok\n", encoding="utf-8")

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            "crypto-safe",
            path=".",
            language="python",
            include_evidence_snippets=True,
            max_evidence_snippets_per_file=1,
            max_evidence_snippet_chars=12,
        )
    )

    assert payload["findings"][0]["evidence"][0]["snippets"] == [
        {"text": "hashlib.md5(", "truncated": True}
    ]


def test_tg_ruleset_scan_can_compare_and_write_baseline(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")
    Path("baseline.json").write_text(
        json.dumps(
            {
                "version": 1,
                "kind": "ruleset-scan-baseline",
                "ruleset": "crypto-safe",
                "language": "python",
                "fingerprints": [
                    hashlib.sha256(
                        json.dumps(
                            {
                                "rule_id": "python-hashlib-md5",
                                "language": "python",
                                "files": ["a.py"],
                            },
                            sort_keys=True,
                        ).encode("utf-8")
                    ).hexdigest()
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            "crypto-safe",
            path=".",
            language="python",
            baseline_path="baseline.json",
            write_baseline="written-baseline.json",
        )
    )
    written = json.loads(Path("written-baseline.json").read_text(encoding="utf-8"))

    assert payload["findings"][0]["status"] == "existing"
    assert payload["baseline"]["existing_findings"] == 1
    assert payload["baseline_written"]["count"] == 1
    assert written["fingerprints"] == [payload["findings"][0]["fingerprint"]]


def test_tg_ruleset_scan_can_apply_suppressions(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "rule_id": "python-hashlib-md5",
                "language": "python",
                "files": ["a.py"],
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    Path("suppressions.json").write_text(
        json.dumps(
            {"version": 1, "kind": "ruleset-scan-suppressions", "fingerprints": [fingerprint]},
            indent=2,
        ),
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            "crypto-safe",
            path=".",
            language="python",
            suppressions_path="suppressions.json",
        )
    )

    assert payload["findings"][0]["status"] == "suppressed"
    assert payload["suppressions"]["suppressed_findings"] == 1


def test_tg_ruleset_scan_can_write_suppressions(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            "crypto-safe",
            path=".",
            language="python",
            write_suppressions="written-suppressions.json",
            justification="Approved suppression for fixture coverage.",
        )
    )
    written = json.loads(Path("written-suppressions.json").read_text(encoding="utf-8"))

    assert payload["suppressions_written"]["count"] == 1
    assert written["entries"][0]["fingerprint"] == payload["findings"][0]["fingerprint"]
    assert written["entries"][0]["justification"] == "Approved suppression for fixture coverage."
    assert written["entries"][0]["created_at"].endswith("Z")


# mcp>=2.4 hands an optional argument sent as "null" to the tool as that text.
@pytest.mark.parametrize(
    "sent", [{}, *({"justification": text} for text in ("null", " null ", "None", "undefined"))]
)
def test_tg_ruleset_scan_write_suppressions_requires_justification(monkeypatch, tmp_path, sent):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")

    result = asyncio.run(
        mcp_server.mcp.call_tool(
            "tg_scan",
            {
                "action": "scan",
                "ruleset": "crypto-safe",
                "path": ".",
                "language": "python",
                "write_baseline": "written-baseline.json",
                "write_suppressions": "written-suppressions.json",
                **sent,
            },
        )
    )
    content = getattr(result, "content", None) or result[0]
    payload = json.loads(content[0].text)

    assert payload["error"]["code"] == "invalid_input"
    assert "justification" in payload["error"]["message"]
    assert not Path("written-suppressions.json").exists()
    assert not Path("written-baseline.json").exists()


def test_tg_ruleset_scan_accepts_no_number_as_justification(monkeypatch, tmp_path):
    """tg_batch calls the tool directly, so no schema check stops a number."""
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline, _FakeAstScanner

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner", _FakeAstScanner)
    monkeypatch.chdir(tmp_path)

    Path("a.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")

    def scan(**output):
        return json.loads(
            mcp_server.tg_ruleset_scan(
                "crypto-safe", path=".", language="python", justification=5, **output
            )
        )

    refused = scan(write_suppressions="written-suppressions.json")
    assert refused["error"]["code"] == "invalid_input"
    assert "justification" in refused["error"]["message"]
    assert "error" not in scan()


def test_tg_ruleset_scan_private_snapshot_preserves_paths_and_evidence(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    source = project / "app.py"
    source.write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            "crypto-safe",
            path=str(project),
            language="python",
            include_evidence_snippets=True,
        )
    )

    finding = next(item for item in payload["findings"] if item["matches"])
    assert finding["files"] == [str(source)]
    assert finding["evidence"][0]["file"] == str(source)
    assert finding["evidence"][0]["match_count"] == 1
    assert finding["evidence"][0]["snippets"][0]["text"] == "hashlib.md5($$$ARGS)"


def test_tg_ruleset_scan_parent_swap_after_pin_scans_private_bytes(monkeypatch, tmp_path):
    import os

    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server
    from tests.unit.test_cli_modes_shared import _FakeAstPipeline

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakeAstPipeline)
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "app.py").write_text("OUTSIDE_SENTINEL_PROVIDER_TOKEN\n", encoding="utf-8")
    parked = tmp_path / "project-parked"
    swapped = False
    blocked: OSError | None = None

    if os.name == "posix":
        real_scandir = os.scandir

        def swap_before_enumeration(path):
            nonlocal swapped
            if isinstance(path, int) and not swapped:
                project.rename(parked)
                project.symlink_to(outside, target_is_directory=True)
                swapped = True
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", swap_before_enumeration)
    else:
        real_iter = mcp_ruleset_snapshot._iter_windows_snapshot_directory

        def swap_before_enumeration(handle):
            nonlocal swapped, blocked
            if not swapped:
                try:
                    project.rename(parked)
                except OSError as exc:
                    blocked = exc
                else:
                    project.symlink_to(outside, target_is_directory=True)
                    swapped = True
            return real_iter(handle)

        monkeypatch.setattr(
            mcp_ruleset_snapshot, "_iter_windows_snapshot_directory", swap_before_enumeration
        )

    payload = json.loads(
        mcp_server.tg_ruleset_scan(
            "crypto-safe",
            path=str(project),
            language="python",
            include_evidence_snippets=True,
        )
    )

    assert swapped or blocked is not None
    assert payload["path"] == str(project)
    assert "OUTSIDE_SENTINEL_PROVIDER_TOKEN" not in json.dumps(payload)
    assert any(
        item["matches"] and item["files"] == [str(project / "app.py")]
        for item in payload["findings"]
    )
    if swapped:
        project.unlink()
        parked.rename(project)


def test_tg_ruleset_scan_missing_rule_source_keeps_structured_error(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")

    payload = json.loads(mcp_server.tg_ruleset_scan(path="."))

    assert payload["error"]["code"] == "invalid_input"


def test_tg_ruleset_scan_snapshot_limit_is_explicit(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server

    monkeypatch.chdir(tmp_path)
    source = tmp_path / "app.py"
    source.write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")
    monkeypatch.setattr(mcp_ruleset_snapshot, "_MCP_RULESET_SNAPSHOT_MAX_BYTES", 1)

    payload = json.loads(mcp_server.tg_ruleset_scan("crypto-safe", path=".", language="python"))

    assert payload["error"]["code"] == "scan_limit"
    assert "128 MiB per-scan total-byte limit" in payload["error"]["message"]


def test_tg_ruleset_scan_snapshot_admission_returns_retryable_resource_limit(monkeypatch, tmp_path):
    from contextlib import ExitStack

    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.py").write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")

    with ExitStack() as admission:
        for _ in range(mcp_ruleset_snapshot._MCP_SNAPSHOT_ADMISSION_SLOTS):
            admission.enter_context(mcp_ruleset_snapshot.snapshot_admission())
        payload = json.loads(mcp_server.tg_ruleset_scan("crypto-safe", path=".", language="python"))

    assert payload["error"]["code"] == "resource_limit"
    assert payload["error"]["retryable"] is True
    assert "retry" in payload["error"]["message"]


def test_confined_mcp_snapshot_admission_is_nonblocking_and_released(tmp_path):
    from contextlib import ExitStack
    from threading import Event, Thread

    from tensor_grep.cli.mcp_path_errors import SnapshotAdmissionError
    from tensor_grep.cli.mcp_ruleset_snapshot import (
        _MCP_SNAPSHOT_ADMISSION_SLOTS,
        confined_mcp_snapshot,
        snapshot_admission,
    )

    source = tmp_path / "source.py"
    source.write_text("value = 1\n", encoding="utf-8")
    entered = Event()
    release = Event()
    finished = Event()
    active = 0
    peak = 0
    lock = threading.Lock()
    failures: list[BaseException] = []

    def hold_snapshot() -> None:
        nonlocal active, peak
        try:
            with confined_mcp_snapshot(tmp_path, source):
                with lock:
                    active += 1
                    peak = max(peak, active)
                entered.set()
                if not release.wait(5):
                    raise AssertionError("snapshot holder was not released")
                with lock:
                    active -= 1
        except BaseException as exc:
            failures.append(exc)
        finally:
            finished.set()

    worker = Thread(target=hold_snapshot)
    worker.start()
    assert entered.wait(5), "first snapshot did not enter"
    with ExitStack() as additional_admissions:
        for _ in range(_MCP_SNAPSHOT_ADMISSION_SLOTS - 1):
            additional_admissions.enter_context(snapshot_admission())
        with pytest.raises(SnapshotAdmissionError):
            with confined_mcp_snapshot(tmp_path, source):
                pytest.fail("an extra snapshot exceeded the process admission cap")
        assert not release.is_set(), "extra call waited instead of refusing"
        assert peak == 1

    release.set()
    assert finished.wait(5), "snapshot holder did not finish cleanup"
    worker.join(5)
    assert not worker.is_alive(), "snapshot holder thread did not terminate"
    assert failures == []

    with confined_mcp_snapshot(tmp_path, source) as snapshot:
        assert snapshot.scan_path.read_text(encoding="utf-8") == "value = 1\n"
    assert peak == 1


@pytest.mark.parametrize("mode", ["directory", "file"])
def test_tg_ruleset_scan_windows_leaf_swap_refuses_unenumerated_bytes(monkeypatch, tmp_path, mode):
    import os

    if os.name != "nt":
        pytest.skip("Windows opened-handle identity check")
    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server

    monkeypatch.chdir(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    source = project / "app.py"
    source.write_text("hashlib.md5($$$ARGS)\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    sentinel = "OUTSIDE_SENTINEL_123\n"
    outside.write_text(sentinel, encoding="utf-8")
    original_stat = source.stat()
    assert outside.stat().st_size == original_stat.st_size
    os.utime(outside, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    real_read = mcp_ruleset_snapshot._read_windows_snapshot_file

    def replace_before_open(path, expected, limit, expected_identity=None, expected_entry=None):
        if path == source:
            source.unlink()
            outside.replace(source)
        return real_read(path, expected, limit, expected_identity, expected_entry)

    monkeypatch.setattr(mcp_ruleset_snapshot, "_read_windows_snapshot_file", replace_before_open)
    scope = source if mode == "file" else project

    payload = json.loads(
        mcp_server.tg_ruleset_scan("crypto-safe", path=str(scope), language="python")
    )

    assert payload["error"]["code"] == "invalid_input"
    assert sentinel not in json.dumps(payload)
    assert source.read_text(encoding="utf-8") == sentinel


def test_ruleset_snapshot_posix_scope_root_swap_is_refused(monkeypatch, tmp_path):
    import os

    if os.name != "posix":
        pytest.skip("POSIX directory descriptor identity check")
    from tensor_grep.cli import mcp_ruleset_snapshot
    from tensor_grep.io import confined

    root = tmp_path / "mcp-root"
    scope = root / "project"
    scope.mkdir(parents=True)
    (scope / "inside.py").write_text("inside = True\n", encoding="utf-8")
    outside = root / "outside"
    outside.mkdir()
    sentinel = "OUTSIDE_SCOPE_SENTINEL_456\n"
    (outside / "outside.py").write_text(sentinel, encoding="utf-8")

    # Positive control: the authorized tree is copied as expected.
    clean_map, is_directory = mcp_ruleset_snapshot._snapshot_ruleset_scope(
        root, scope, tmp_path / "clean-snapshot"
    )
    assert is_directory
    assert (tmp_path / "clean-snapshot" / "inside.py").read_text(
        encoding="utf-8"
    ) == "inside = True\n"
    assert all(
        Path(original) == scope or Path(original).parent == scope for original in clean_map.values()
    )

    real_pin = confined.pin_confined_directory
    calls = 0
    from contextlib import contextmanager

    @contextmanager
    def swap_before_walk(trusted, directory):
        nonlocal calls
        if directory == scope:
            calls += 1
            if calls == 1:
                parked = root / "parked-project"
                scope.rename(parked)
                outside.rename(scope)
        with real_pin(trusted, directory) as pinned:
            yield pinned

    monkeypatch.setattr(confined, "pin_confined_directory", swap_before_walk)
    with pytest.raises(OSError, match="changed before snapshot traversal"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(root, scope, tmp_path / "raced-snapshot")
    raced = tmp_path / "raced-snapshot"
    if raced.exists():
        assert sentinel not in "".join(
            path.read_text(encoding="utf-8") for path in raced.rglob("*.py")
        )


def test_ruleset_snapshot_windows_child_directory_swap_is_refused(monkeypatch, tmp_path):
    import os

    if os.name != "nt":
        pytest.skip("Windows opened-directory identity check")
    from tensor_grep.cli import mcp_ruleset_snapshot

    root = tmp_path / "mcp-root"
    scope = root / "project"
    child = scope / "child"
    child.mkdir(parents=True)
    (child / "inside.py").write_text("inside = True\n", encoding="utf-8")
    child_stat = child.stat()
    os.utime(child, ns=(child_stat.st_atime_ns, child_stat.st_mtime_ns))
    outside = root / "outside-child"
    outside.mkdir()
    sentinel = "OUTSIDE_SCOPE_SENTINEL_789\n"
    (outside / "outside.py").write_text(sentinel, encoding="utf-8")

    # Positive control: the expected child directory copies successfully.
    clean_map, is_directory = mcp_ruleset_snapshot._snapshot_ruleset_scope(
        root, scope, tmp_path / "clean-windows-snapshot"
    )
    assert is_directory
    assert (tmp_path / "clean-windows-snapshot" / "child" / "inside.py").exists()
    assert str(child / "inside.py") in clean_map.values()

    real_open = mcp_ruleset_snapshot._open_windows_snapshot_directory
    swapped = False

    def swap_before_open(path, expected, expected_identity=None, expected_entry=None):
        nonlocal swapped
        if path == child and not swapped:
            swapped = True
            child.rename(scope / "parked-child")
            outside.rename(child)
        return real_open(path, expected, expected_identity, expected_entry)

    monkeypatch.setattr(mcp_ruleset_snapshot, "_open_windows_snapshot_directory", swap_before_open)
    with pytest.raises(OSError, match="differs from confined object"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(
            root, scope, tmp_path / "raced-windows-snapshot"
        )
    raced = tmp_path / "raced-windows-snapshot"
    assert not raced.exists() or sentinel not in "".join(
        path.read_text(encoding="utf-8") for path in raced.rglob("*.py")
    )


def test_ruleset_snapshot_refuses_scope_swapped_after_primary_confinement(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server

    root = tmp_path / "mcp-root"
    scope = root / "project"
    scope.mkdir(parents=True)
    (scope / "inside.py").write_text("inside = True\n", encoding="utf-8")
    outside = root / "outside"
    outside.mkdir()
    sentinel = "OUTSIDE_SCOPE_SENTINEL_AFTER_AUTH\n"
    (outside / "outside.py").write_text(sentinel, encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(root))

    confined, receipt = mcp_server._confine_mcp_path(str(scope), label="path", return_identity=True)
    parked = root / "parked-project"
    scope.rename(parked)
    outside.rename(scope)

    with pytest.raises(OSError, match="differs from confined object"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(
            root,
            confined,
            tmp_path / "post-auth-race-snapshot",
            expected_source_identity=receipt,
        )
    raced = tmp_path / "post-auth-race-snapshot"
    assert not raced.exists() or sentinel not in "".join(
        path.read_text(encoding="utf-8") for path in raced.rglob("*.py")
    )


@pytest.mark.parametrize("platform", ["posix", "windows"])
def test_ruleset_snapshot_rejects_entry_moved_in_after_enumeration(monkeypatch, tmp_path, platform):
    import os

    if platform == "posix" and os.name != "posix":
        pytest.skip("POSIX directory-fd enumeration identity")
    if platform == "windows" and os.name != "nt":
        pytest.skip("Windows handle-bound directory enumeration identity")

    from tensor_grep.cli import mcp_ruleset_snapshot

    root = tmp_path / "mcp-root"
    scope = root / "project"
    scope.mkdir(parents=True)
    source = scope / "app.py"
    source.write_text("inside = 123\n", encoding="utf-8")
    outside = root / "outside.py"
    sentinel = "OUTSIDE12345\n"
    outside.write_text(sentinel, encoding="utf-8")
    original_stat = source.stat()
    assert outside.stat().st_size == original_stat.st_size
    os.utime(outside, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    # Positive control: an unchanged authorized entry is copied.
    mapping, is_directory = mcp_ruleset_snapshot._snapshot_ruleset_scope(
        root, scope, tmp_path / f"positive-{platform}"
    )
    assert is_directory
    assert (tmp_path / f"positive-{platform}" / "app.py").read_text(encoding="utf-8") == (
        "inside = 123\n"
    )
    assert str(source) in mapping.values()

    if platform == "posix":
        real_scandir = os.scandir
        scope_identity = (scope.stat().st_dev, scope.stat().st_ino)
        swapped = False

        class _ScandirEntries:
            def __init__(self, items):
                self._items = items

            def __enter__(self):
                return iter(self._items)

            def __exit__(self, *_exc):
                return False

            def __iter__(self):
                return iter(self._items)

        def enumerate_then_swap(directory_fd):
            nonlocal swapped
            iterator = real_scandir(directory_fd)
            entries = list(iterator)
            iterator.close()
            if isinstance(directory_fd, int):
                current = os.fstat(directory_fd)
                if (current.st_dev, current.st_ino) == scope_identity and not swapped:
                    swapped = True
                    source.rename(scope / "parked-app.py")
                    outside.rename(source)
            return _ScandirEntries(entries)

        monkeypatch.setattr(os, "scandir", enumerate_then_swap)
    else:
        from tensor_grep.cli import session_daemon_winsec as winsec

        real_iter = mcp_ruleset_snapshot._iter_windows_snapshot_directory
        scope_handle = mcp_ruleset_snapshot._open_windows_snapshot_directory(scope, scope.stat())
        scope_identity = winsec.file_id_info(scope_handle)
        winsec.close_handle(scope_handle)
        swapped = False

        def enumerate_then_swap(handle):
            nonlocal swapped
            entries = list(real_iter(handle))
            if winsec.file_id_info(handle) == scope_identity and not swapped:
                swapped = True
                source.rename(scope / "parked-app.py")
                outside.rename(source)
            return iter(entries)

        monkeypatch.setattr(
            mcp_ruleset_snapshot, "_iter_windows_snapshot_directory", enumerate_then_swap
        )

    with pytest.raises(OSError, match="changed after directory enumeration"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(root, scope, tmp_path / f"raced-{platform}")
    raced = tmp_path / f"raced-{platform}"
    assert not raced.exists() or sentinel not in "".join(
        path.read_text(encoding="utf-8") for path in raced.rglob("*.py")
    )


def test_windows_snapshot_handle_enumerator_paginates_and_handles_empty_dir(tmp_path):
    import os

    if os.name != "nt":
        pytest.skip("Windows handle-bound directory enumeration")
    from tensor_grep.cli import mcp_ruleset_snapshot
    from tensor_grep.cli import session_daemon_winsec as winsec

    directory = tmp_path / "enumeration"
    directory.mkdir()
    paths = [directory / f"entry-{index:04d}-{'x' * 64}.py" for index in range(800)]
    for path in paths:
        path.touch()
    handle = mcp_ruleset_snapshot._open_windows_snapshot_directory(directory, directory.stat())
    try:
        observed = list(mcp_ruleset_snapshot._iter_windows_snapshot_directory(handle))
    finally:
        winsec.close_handle(handle)
    observed_ids = {entry.name: entry.file_id for entry in observed}
    assert len(observed_ids) == len(paths)
    assert all(observed_ids[path.name] == path.stat().st_ino for path in paths)
    by_name = {entry.name: entry for entry in observed}
    assert all(
        by_name[path.name].end_of_file == path.stat().st_size
        and by_name[path.name].file_attributes == path.stat().st_file_attributes
        and mcp_ruleset_snapshot._windows_filetime_ns(by_name[path.name].creation_time)
        == path.stat().st_ctime_ns
        and mcp_ruleset_snapshot._windows_filetime_ns(by_name[path.name].last_write_time)
        == path.stat().st_mtime_ns
        for path in paths
    )

    empty = tmp_path / "empty-enumeration"
    empty.mkdir()
    empty_handle = mcp_ruleset_snapshot._open_windows_snapshot_directory(empty, empty.stat())
    try:
        assert list(mcp_ruleset_snapshot._iter_windows_snapshot_directory(empty_handle)) == []
    finally:
        winsec.close_handle(empty_handle)


def test_windows_snapshot_refuses_filesystem_without_ntfs_identity_semantics(monkeypatch, tmp_path):
    import os

    if os.name != "nt":
        pytest.skip("Windows filesystem identity policy")
    from tensor_grep.cli import mcp_ruleset_snapshot

    root = tmp_path / "mcp-root"
    scope = root / "project"
    scope.mkdir(parents=True)
    (scope / "app.py").write_text("inside = 123\n", encoding="utf-8")
    monkeypatch.setattr(mcp_ruleset_snapshot, "_windows_filesystem_name", lambda _handle: "FAT")

    with pytest.raises(OSError, match="require NTFS"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(
            root, scope, tmp_path / "unsupported-filesystem"
        )


def test_windows_snapshot_refuses_remote_ntfs_volume(monkeypatch, tmp_path):
    import os

    if os.name != "nt":
        pytest.skip("Windows remote-volume identity policy")
    from tensor_grep.cli import mcp_ruleset_snapshot

    root = tmp_path / "mcp-root"
    scope = root / "project"
    scope.mkdir(parents=True)
    (scope / "app.py").write_text("inside = 123\n", encoding="utf-8")
    monkeypatch.setattr(mcp_ruleset_snapshot, "_windows_volume_is_remote", lambda _handle: True)
    monkeypatch.setattr(mcp_ruleset_snapshot, "_windows_filesystem_name", lambda _handle: "NTFS")

    with pytest.raises(OSError, match="remote volumes"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(root, scope, tmp_path / "remote-filesystem")


@pytest.mark.parametrize(
    "field",
    ["end_of_file", "creation_time", "last_write_time", "change_time", "file_attributes"],
)
def test_windows_snapshot_rejects_enumeration_metadata_mismatch(tmp_path, monkeypatch, field):
    import os
    from dataclasses import replace

    if os.name != "nt":
        pytest.skip("Windows handle-bound enumeration metadata")
    from tensor_grep.cli import mcp_ruleset_snapshot

    root = tmp_path / "mcp-root"
    scope = root / "project"
    scope.mkdir(parents=True)
    (scope / "app.py").write_text("inside = 123\n", encoding="utf-8")
    real_iter = mcp_ruleset_snapshot._iter_windows_snapshot_directory

    def alter_metadata(handle, *, restart=False):
        entries = list(real_iter(handle, restart=restart))
        return iter(
            replace(entry, **{field: getattr(entry, field) + 1})
            if entry.name == "app.py"
            else entry
            for entry in entries
        )

    monkeypatch.setattr(mcp_ruleset_snapshot, "_iter_windows_snapshot_directory", alter_metadata)
    with pytest.raises(OSError, match="enumeration"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(
            root, scope, tmp_path / f"metadata-mismatch-{field}"
        )


def test_windows_snapshot_refreshes_delayed_file_metadata_on_same_object(monkeypatch):
    from dataclasses import replace

    from tensor_grep.cli import mcp_ruleset_snapshot

    enumerated = mcp_ruleset_snapshot._WindowsSnapshotEntry(
        "baseline.json", 17, 100, 200, 300, 400, 0x20
    )
    refreshed = replace(enumerated, change_time=401)
    calls = []

    def enumerate_again(_handle, *, restart=False):
        calls.append(restart)
        return iter([refreshed])

    monkeypatch.setattr(mcp_ruleset_snapshot, "_iter_windows_snapshot_directory", enumerate_again)

    assert mcp_ruleset_snapshot._refresh_windows_snapshot_entry(object(), enumerated) == refreshed
    assert calls == [True]


def test_windows_snapshot_metadata_refresh_refuses_replaced_entry(monkeypatch):
    from dataclasses import replace

    from tensor_grep.cli import mcp_ruleset_snapshot

    enumerated = mcp_ruleset_snapshot._WindowsSnapshotEntry(
        "baseline.json", 17, 100, 200, 300, 400, 0x20
    )
    replaced = replace(enumerated, file_id=18)
    monkeypatch.setattr(
        mcp_ruleset_snapshot,
        "_iter_windows_snapshot_directory",
        lambda _handle, *, restart=False: iter([replaced]),
    )

    with pytest.raises(OSError, match="identity changed"):
        mcp_ruleset_snapshot._refresh_windows_snapshot_entry(object(), enumerated)


def test_windows_single_file_snapshot_binds_confined_parent_before_leaf(tmp_path, monkeypatch):
    import os

    if os.name != "nt":
        pytest.skip("Windows parent FILE_ID_INFO check")
    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server

    root = tmp_path / "mcp-root"
    source_parent = root / "project"
    source_parent.mkdir(parents=True)
    source = source_parent / "app.py"
    source.write_text("inside = 123\n", encoding="utf-8")
    outside_parent = root / "outside-parent"
    outside_parent.mkdir()
    outside = outside_parent / "app.py"
    sentinel = "outside = 12\n"
    outside.write_text(sentinel, encoding="utf-8")
    original_stat = source.stat()
    os.utime(outside, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    monkeypatch.setenv("TG_MCP_ROOT", str(root))

    confined, receipt = mcp_server._confine_mcp_path(
        str(source), label="path", return_identity=True
    )
    clean_map, is_directory = mcp_ruleset_snapshot._snapshot_ruleset_scope(
        root, confined, tmp_path / "positive-file-parent", expected_source_identity=receipt
    )
    assert not is_directory
    assert (tmp_path / "positive-file-parent" / "app.py").read_text(encoding="utf-8") == (
        "inside = 123\n"
    )
    assert str(source) in clean_map.values()

    parked = root / "parked-project"
    source_parent.rename(parked)
    outside_parent.rename(source_parent)
    with pytest.raises(OSError, match="parent differs from confined object"):
        mcp_ruleset_snapshot._snapshot_ruleset_scope(
            root,
            confined,
            tmp_path / "raced-file-parent",
            expected_source_identity=receipt,
        )
    raced = tmp_path / "raced-file-parent" / "app.py"
    assert not raced.exists() or sentinel not in raced.read_text(encoding="utf-8")
