import io
import json
from pathlib import Path

import pytest

from tensor_grep.backends.ast_backend import AstBackend as RealAstBackend
from tensor_grep.backends.ast_wrapper_backend import (
    AstGrepWrapperBackend as RealAstGrepWrapperBackend,
)
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import ConfigurationError
from tensor_grep.core.result import MatchLine, SearchResult


class AstBackend:
    def is_available(self):
        return False


class AstGrepWrapperBackend:
    search_project_calls = 0
    search_many_calls = 0

    def is_available(self):
        return True

    def search(self, file_path, pattern, config=None) -> SearchResult:
        _ = file_path
        _ = pattern
        _ = config
        return SearchResult(
            matches=[],
            matched_file_paths=["a.py"],
            total_files=1,
            total_matches=1,
            routing_backend="AstGrepWrapperBackend",
        )

    def search_many(self, file_paths, pattern, config=None) -> SearchResult:
        _ = file_paths
        _ = pattern
        _ = config
        type(self).search_many_calls += 1
        return SearchResult(
            matches=[],
            matched_file_paths=["a.py"],
            total_files=1,
            total_matches=1,
            routing_backend="AstGrepWrapperBackend",
        )

    def search_project(self, root_path: str, config_path: str) -> dict[str, SearchResult]:
        _ = root_path
        _ = config_path
        type(self).search_project_calls += 1
        return {
            "error-rule": SearchResult(
                matches=[],
                matched_file_paths=["a.py"],
                total_files=1,
                total_matches=1,
                routing_backend="AstGrepWrapperBackend",
                routing_reason="ast_grep_project_scan_json",
            )
        }


class _AvailableAstBackend:
    def is_available(self):
        return True


class _UnavailableAstGrepWrapperBackend:
    def is_available(self):
        return False


class _CountingWrapperBackend(AstGrepWrapperBackend):
    init_count = 0

    def __init__(self):
        type(self).init_count += 1


@pytest.fixture(autouse=True)
def clear_ast_caches():
    from tensor_grep.cli import ast_workflows

    ast_workflows._BACKEND_AVAILABILITY.clear()
    ast_workflows._CACHED_BACKENDS.clear()
    yield
    ast_workflows._BACKEND_AVAILABILITY.clear()
    ast_workflows._CACHED_BACKENDS.clear()


@pytest.fixture
def real_wrapper_backend() -> RealAstGrepWrapperBackend:
    backend = RealAstGrepWrapperBackend()
    if not backend.is_available():
        pytest.skip("the optional ast-grep wrapper CLI is not installed")
    return backend


@pytest.fixture
def real_native_backend() -> RealAstBackend:
    backend = RealAstBackend()
    if not backend.is_available():
        pytest.skip("the optional tree-sitter AST backend is not available")
    return backend


def test_scan_command_should_reuse_backend_selection_per_rule(monkeypatch, tmp_path, capsys):
    from tensor_grep.cli.ast_workflows import scan_command

    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend",
        AstBackend,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _CountingWrapperBackend,
    )
    _CountingWrapperBackend.init_count = 0
    AstGrepWrapperBackend.search_project_calls = 0
    AstGrepWrapperBackend.search_many_calls = 0

    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs:\n  - rules\nlanguage: python\n",
        encoding="utf-8",
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "rule_a.yml").write_text(
        "id: rule-a\nlanguage: python\nrule:\n  pattern: ERROR_A\n",
        encoding="utf-8",
    )
    (tmp_path / "rules" / "rule_b.yml").write_text(
        "id: rule-b\nlanguage: python\nrule:\n  pattern: ERROR_B\n",
        encoding="utf-8",
    )
    (tmp_path / "a.py").write_text("ERROR_A\nERROR_B\n", encoding="utf-8")

    exit_code = scan_command(str(tmp_path / "sgconfig.yml"))

    _ = capsys.readouterr()
    assert exit_code == 0
    assert _CountingWrapperBackend.init_count == 1


def test_scan_command_should_use_wrapper_project_fast_path(monkeypatch, tmp_path, capsys):
    from tensor_grep.cli.ast_workflows import scan_command

    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend",
        AstBackend,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        AstGrepWrapperBackend,
    )
    AstGrepWrapperBackend.search_project_calls = 0
    AstGrepWrapperBackend.search_many_calls = 0

    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs:\n  - rules\nlanguage: python\n",
        encoding="utf-8",
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "error.yml").write_text(
        "id: error-rule\nlanguage: python\nrule:\n  pattern: ERROR\n",
        encoding="utf-8",
    )
    (tmp_path / "a.py").write_text("ERROR in file\n", encoding="utf-8")

    exit_code = scan_command(str(tmp_path / "sgconfig.yml"))

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "[scan] rule=error-rule lang=python matches=1 files=1" in captured.out
    assert AstGrepWrapperBackend.search_project_calls == 1
    assert AstGrepWrapperBackend.search_many_calls == 0


def test_scan_command_reports_wrapper_runtime_errors_without_traceback(
    monkeypatch, tmp_path, capsys
):
    from tensor_grep.cli.ast_workflows import scan_command

    class ErroringAstGrepWrapperBackend:
        def is_available(self):
            return True

        def search_project(self, root_path: str, config_path: str):
            _ = root_path
            _ = config_path
            raise RuntimeError("ast-grep failed with exit code 8: invalid language")

        def search_many(self, file_paths, pattern, config=None):
            _ = file_paths
            _ = pattern
            _ = config
            raise RuntimeError("ast-grep failed with exit code 8: invalid language")

    ErroringAstGrepWrapperBackend.__name__ = "AstGrepWrapperBackend"

    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend",
        AstBackend,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        ErroringAstGrepWrapperBackend,
    )

    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs:\n  - rules\nlanguage: python\n",
        encoding="utf-8",
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "error.yml").write_text(
        "id: error-rule\nlanguage: python\nrule:\n  pattern: ERROR\n",
        encoding="utf-8",
    )
    (tmp_path / "a.py").write_text("ERROR in file\n", encoding="utf-8")

    exit_code = scan_command(str(tmp_path / "sgconfig.yml"))

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Error: ast-grep failed with exit code 8: invalid language" in captured.err
    assert "Traceback" not in captured.err


def test_test_command_reports_unsupported_case_language_without_traceback(tmp_path, capsys):
    from tensor_grep.cli.ast_workflows import test_command

    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs:\n  - rules\ntestDirs:\n  - tests\nlanguage: python\n",
        encoding="utf-8",
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "error.yml").write_text(
        "id: error-rule\nlanguage: python\nrule:\n  pattern: ERROR\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "error-test.yml").write_text(
        "\n".join([
            "tests:",
            "  - id: unsupported-language",
            "    ruleId: error-rule",
            "    language: Dart",
            "    valid:",
            "      - OK",
        ]),
        encoding="utf-8",
    )

    exit_code = test_command(str(tmp_path / "sgconfig.yml"))

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Unsupported AST language Dart" in captured.err
    assert "Traceback" not in captured.err


def test_test_command_distinguishes_linked_rule_with_empty_pattern(tmp_path, capsys):
    from tensor_grep.cli.ast_workflows import test_command

    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n", encoding="utf-8"
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "empty.yml").write_text(
        "id: empty-rule\nlanguage: python\nrule:\n  pattern: ''\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "empty.yml").write_text(
        "id: empty-test\nruleId: empty-rule\nvalid: [other(1)]\ninvalid: [TODO_REPLACE_ME(1)]\n",
        encoding="utf-8",
    )

    exit_code = test_command(str(tmp_path / "sgconfig.yml"))

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "empty.yml:empty-test: rule empty-rule has an empty pattern" in captured.err
    assert "missing pattern or ruleId" not in captured.err


def test_scan_ignores_unused_empty_pattern_rule(tmp_path, capsys):
    from tensor_grep.cli.ast_workflows import scan_command

    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs: [rules]\nlanguage: python\n", encoding="utf-8"
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "valid.yml").write_text(
        "id: valid-rule\nlanguage: python\nrule:\n  pattern: ERROR\n", encoding="utf-8"
    )
    (tmp_path / "rules" / "unused-empty.yml").write_text(
        "id: unused-empty\nlanguage: python\nrule:\n  pattern: ''\n", encoding="utf-8"
    )
    (tmp_path / "source.py").write_text("ERROR\n", encoding="utf-8")

    exit_code = scan_command(str(tmp_path / "sgconfig.yml"), json_mode=True)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "valid-rule" in captured.out
    assert "unused-empty" not in captured.out


def test_LinkedRule_EmptyCasePattern_UsesLinkedWrapperPattern(
    tmp_path, capsys, real_wrapper_backend
) -> None:
    from tensor_grep.cli.ast_workflows import test_command

    _ = real_wrapper_backend
    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n", encoding="utf-8"
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "error.yml").write_text(
        "id: error-rule\nlanguage: python\nrule:\n  pattern: ERROR\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "linked.yml").write_text(
        "id: linked-empty-case\nruleId: error-rule\npattern: ''\nvalid: [PASS]\ninvalid: [ERROR]\n",
        encoding="utf-8",
    )

    exit_code = test_command(str(tmp_path / "sgconfig.yml"))

    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert "cases=2" in captured.out
    assert "ast-grep structural matching" in captured.out


def test_AstSelection_WrapperAbsent_PreservesNativeQuerySemantics(
    tmp_path, monkeypatch, capsys, real_native_backend
) -> None:
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import test_command

    _ = real_native_backend
    original_check = ast_workflows._check_backend_available
    monkeypatch.setattr(
        ast_workflows,
        "_check_backend_available",
        lambda name: False if name == "AstGrepWrapperBackend" else original_check(name),
    )
    assert not ast_workflows._check_backend_available("AstGrepWrapperBackend")
    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n", encoding="utf-8"
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "error.yml").write_text(
        "id: error-rule\nlanguage: python\nrule:\n  pattern: ERROR\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "linked.yml").write_text(
        "id: linked-empty-case\nruleId: error-rule\npattern: ''\n"
        "valid: [ERROR]\ninvalid: ['ERROR (']\n",
        encoding="utf-8",
    )
    exit_code = test_command(str(tmp_path / "sgconfig.yml"))

    captured = capsys.readouterr()
    assert isinstance(real_native_backend, RealAstBackend)
    assert exit_code == 0, captured.err
    assert "cases=2" in captured.out
    assert "native AST matching" in captured.out


@pytest.mark.parametrize(
    ("snippet", "expected_matches"),
    [("ERROR\n", 0), ("ERROR (\n", 1)],
)
def test_NativeAstQuery_ErrorNodeCounts(
    snippet: str,
    expected_matches: int,
    tmp_path,
    real_native_backend: RealAstBackend,
) -> None:
    source_path = tmp_path / "source.py"
    source_path.write_text(snippet, encoding="utf-8")
    config = SearchConfig(ast=True, lang="python", query_pattern="ERROR", ast_prefer_native=True)

    result = real_native_backend.search(str(source_path), "ERROR", config=config)

    assert result.total_matches == expected_matches


def test_ast_project_data_cache_invalidation(tmp_path, monkeypatch):
    import time

    from tensor_grep.cli.ast_workflows import _load_ast_project_data

    # Setup mock project
    config_path = tmp_path / "sgconfig.yml"
    config_path.write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n", encoding="utf-8"
    )

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    rule_file = rules_dir / "rule.yml"
    rule_file.write_text("id: rule1\npattern: OLD_PATTERN\n", encoding="utf-8")

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "test.yml"
    test_file.write_text(
        'id: test1\nruleId: rule1\nvalid: ["valid"]\ninvalid: ["invalid"]\n', encoding="utf-8"
    )

    src_file = tmp_path / "a.py"
    src_file.write_text("OLD_PATTERN\n", encoding="utf-8")

    # Ensure mtimes are distinct if needed, though most OS have sub-second precision now
    time.sleep(0.1)

    # 1. Initial load (Cache Miss)
    project_cfg, rule_specs, candidate_files, test_data, _hints = _load_ast_project_data(
        str(config_path)
    )
    assert rule_specs[0]["pattern"] == "OLD_PATTERN"
    assert "a.py" in [Path(f).name for f in candidate_files]
    assert test_data[0]["cases"][0]["id"] == "test1"

    # 2. Modify rule file -> should invalidate
    time.sleep(0.1)
    rule_file.write_text("id: rule1\npattern: NEW_PATTERN\n", encoding="utf-8")
    project_cfg, rule_specs, candidate_files, test_data, _hints = _load_ast_project_data(
        str(config_path)
    )
    assert rule_specs[0]["pattern"] == "NEW_PATTERN"

    # 3. Modify test file -> should invalidate
    time.sleep(0.1)
    test_file.write_text('id: test_updated\nruleId: rule1\nvalid: ["v2"]\n', encoding="utf-8")
    project_cfg, rule_specs, candidate_files, test_data, _hints = _load_ast_project_data(
        str(config_path)
    )
    assert test_data[0]["cases"][0]["id"] == "test_updated"

    # 4. Add source file -> should invalidate (via root_dir mtime)
    time.sleep(0.1)
    (tmp_path / "b.py").write_text("content\n", encoding="utf-8")
    project_cfg, rule_specs, candidate_files, test_data, _hints = _load_ast_project_data(
        str(config_path)
    )
    assert "b.py" in [Path(f).name for f in candidate_files]

    # 4.5 Add source file in nested directory -> should invalidate (via sub-dir mtime)
    time.sleep(0.1)
    sub_dir = tmp_path / "pkg" / "sub"
    sub_dir.mkdir(parents=True)
    nested_file = sub_dir / "c.py"
    nested_file.write_text("pattern\n", encoding="utf-8")
    _project_cfg, _rule_specs, candidate_files, _test_data, _hints = _load_ast_project_data(
        str(config_path)
    )
    assert "c.py" in [Path(f).name for f in candidate_files]

    # 4.6 Remove nested source file -> should invalidate
    time.sleep(0.1)
    nested_file.unlink()
    _project_cfg, _rule_specs, candidate_files, _test_data, _hints = _load_ast_project_data(
        str(config_path)
    )
    assert "c.py" not in [Path(f).name for f in candidate_files]

    # 5. Modify config file -> should invalidate
    time.sleep(0.1)
    config_path.write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: javascript\n", encoding="utf-8"
    )
    project_cfg, _rule_specs, _candidate_files, _test_data, _hints = _load_ast_project_data(
        str(config_path)
    )
    assert project_cfg["language"] == "javascript"


def test_collect_candidate_files_should_include_traversed_tree_dirs(tmp_path, monkeypatch):
    from tensor_grep.cli.ast_workflows import _collect_candidate_files
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.io.directory_scanner import DirectoryScanner

    monkeypatch.setattr("tensor_grep.io.directory_scanner.HAS_RUST_SCANNER", False)

    nested_dir = tmp_path / "pkg" / "sub"
    nested_dir.mkdir(parents=True)
    nested_file = nested_dir / "example.py"
    nested_file.write_text("print('ok')\n", encoding="utf-8")

    scanner = DirectoryScanner(SearchConfig(ast=True, ast_prefer_native=True, lang="python"))
    candidate_files, _, tree_dirs = _collect_candidate_files(scanner, [str(tmp_path)])

    assert str(nested_file) in candidate_files
    assert str(tmp_path / "pkg") in tree_dirs
    assert str(nested_dir) in tree_dirs


def test_ast_project_data_cache_should_invalidate_when_traversed_tree_dir_changes(
    tmp_path, monkeypatch
):
    import time

    from tensor_grep.cli.ast_workflows import (
        _collect_candidate_files,
        _get_cache_dir,
        _load_ast_project_data,
    )
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.io.directory_scanner import DirectoryScanner

    monkeypatch.setattr("tensor_grep.io.directory_scanner.HAS_RUST_SCANNER", False)

    config_path = tmp_path / "sgconfig.yml"
    config_path.write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n", encoding="utf-8"
    )

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    rule_file = rules_dir / "rule.yml"
    rule_file.write_text("id: rule1\npattern: OLD_PATTERN\n", encoding="utf-8")

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "test.yml"
    test_file.write_text("id: test1\nruleId: rule1\nvalid: [ok]\n", encoding="utf-8")

    nested_dir = tmp_path / "pkg" / "sub"
    nested_dir.mkdir(parents=True)
    existing_file = nested_dir / "existing.py"
    existing_file.write_text("OLD_PATTERN\n", encoding="utf-8")

    project_cfg, rule_specs, candidate_files, test_data, hints = _load_ast_project_data(
        str(config_path)
    )

    scanner = DirectoryScanner(SearchConfig(ast=True, ast_prefer_native=True, lang="python"))
    _, _, tree_dirs = _collect_candidate_files(scanner, [str(tmp_path)])
    tree_dirs_meta = {path: Path(path).stat().st_mtime_ns for path in tree_dirs}

    cache_dir = _get_cache_dir(tmp_path)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "project_data_v6.json"
    cache_payload = {
        "project_cfg": {
            **project_cfg,
            "config_path": str(project_cfg["config_path"]),
            "root_dir": str(project_cfg["root_dir"]),
        },
        "rule_specs": rule_specs,
        "candidate_files": candidate_files,
        "test_data": test_data,
        "orchestration_hints": hints,
        "validation_metadata": {
            "rule_files": {str(rule_file): rule_file.stat().st_mtime_ns},
            "test_files": {str(test_file): test_file.stat().st_mtime_ns},
            "tree_dirs": tree_dirs_meta,
        },
    }
    cache_file.write_text(json.dumps(cache_payload), encoding="utf-8")

    time.sleep(0.1)
    added_file = nested_dir / "added.py"
    added_file.write_text("OLD_PATTERN\n", encoding="utf-8")

    _project_cfg, _rule_specs, refreshed_candidate_files, _test_data, _hints = (
        _load_ast_project_data(str(config_path))
    )

    assert str(added_file) in refreshed_candidate_files


def test_load_yaml_dict_recovers_from_partial_yaml_cache(tmp_path, monkeypatch):
    import yaml

    from tensor_grep.cli import ast_workflows

    config_path = tmp_path / "sgconfig.yml"
    config_path.write_text("ruleDirs: [rules]\nlanguage: python\n", encoding="utf-8")
    monkeypatch.setattr(ast_workflows, "_YAML_MODULE", yaml)
    monkeypatch.setattr(ast_workflows, "_YAML_LOADER", None)

    payload = ast_workflows._load_yaml_dict(config_path)

    assert payload["ruleDirs"] == ["rules"]


def test_load_yaml_dict_recovers_from_stale_invalid_yaml_loader(tmp_path, monkeypatch):
    import yaml

    from tensor_grep.cli import ast_workflows

    class BrokenLoader(yaml.SafeLoader):
        DEFAULT_SCALAR_TAG = None

    config_path = tmp_path / "sgconfig.yml"
    config_path.write_text("ruleDirs: [rules]\nlanguage: python\n", encoding="utf-8")
    monkeypatch.setattr(ast_workflows, "_YAML_MODULE", yaml)
    monkeypatch.setattr(ast_workflows, "_YAML_LOADER", BrokenLoader)

    payload = ast_workflows._load_yaml_dict(config_path)

    assert payload["ruleDirs"] == ["rules"]


def test_select_ast_backend_name_for_pattern_should_prefer_native_for_native_shapes():
    from tensor_grep.cli.ast_workflows import _select_ast_backend_name_for_pattern

    assert _select_ast_backend_name_for_pattern("(function_definition)", "python") == "AstBackend"
    assert _select_ast_backend_name_for_pattern("function_definition", "python") == "AstBackend"


def test_select_ast_backend_name_for_pattern_should_use_wrapper_for_ast_grep_patterns():
    from tensor_grep.cli.ast_workflows import _select_ast_backend_name_for_pattern

    assert _select_ast_backend_name_for_pattern("def $FUNC():", "python") == "AstGrepWrapperBackend"


def test_select_ast_backend_should_reject_wrapper_pattern_when_wrapper_is_unavailable(
    monkeypatch,
):
    from tensor_grep.cli.ast_workflows import _select_ast_backend_for_pattern

    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend",
        _AvailableAstBackend,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _UnavailableAstGrepWrapperBackend,
    )

    with pytest.raises(ConfigurationError, match="ast-grep"):
        _select_ast_backend_for_pattern(
            SearchConfig(
                ast=True,
                ast_prefer_native=True,
                lang="python",
                query_pattern="return 1",
            ),
            "return 1",
            {},
        )


def test_select_ast_backend_should_reject_ast_grep_metavariable_pattern_when_wrapper_is_unavailable(
    monkeypatch,
):
    """Regression (#141 council-correction): `$NAME`/`$$$ARGS` metavariable syntax is
    ast-grep-wrapper-only -- native tree-sitter's query DSL has no metavariable concept, so
    `_select_ast_backend_for_pattern`'s `pattern_kind` classifier must mark these patterns
    "wrapper", not "native", even with `ast_prefer_native=True` and the native AstBackend
    AVAILABLE. With the wrapper unavailable, `tg run`/`tg scan`'s backend selector
    (cli/ast_workflows.py ~990) must raise the structured ConfigurationError (Backend Fail-Closed
    Contract) instead of silently falling through to native tree-sitter, which cannot serve
    metavariable patterns at all and would return wrong (usually zero) results."""
    from tensor_grep.cli.ast_workflows import _select_ast_backend_for_pattern

    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend",
        _AvailableAstBackend,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _UnavailableAstGrepWrapperBackend,
    )

    for metavar_pattern in ("$NAME", "$$$ARGS"):
        with pytest.raises(ConfigurationError, match="ast-grep"):
            _select_ast_backend_for_pattern(
                SearchConfig(
                    ast=True,
                    ast_prefer_native=True,
                    lang="python",
                    query_pattern=metavar_pattern,
                ),
                metavar_pattern,
                {},
            )


def test_select_ast_backend_prefers_wrapper_when_ast_grep_available(monkeypatch):
    """Invariant C (delete-dead-lsp-tensor-gnn): with ast-grep AVAILABLE, tg run/tg scan MUST
    select the wrapper even for a native-shaped pattern with ast_prefer_native=True. This is the
    exact production scenario the review flagged: tree-sitter present (native is_available now
    True) + ast-grep present. The native tree-sitter AstBackend uses a different query DSL and
    returns different results, so it must NOT be silently preferred -- that would change results
    for every ast-grep + tree-sitter box without CUDA. (Native-as-CPU-default is task #141.)
    """
    from tensor_grep.cli.ast_workflows import _select_ast_backend_for_pattern

    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", _AvailableAstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend", AstGrepWrapperBackend
    )

    backend = _select_ast_backend_for_pattern(
        SearchConfig(ast=True, ast_prefer_native=True, lang="python", query_pattern="identifier"),
        "identifier",
        {},
    )

    # Wrapper wins despite native being available AND ast_prefer_native=True + native pattern.
    assert isinstance(backend, AstGrepWrapperBackend)
    assert not isinstance(backend, _AvailableAstBackend)


def test_select_ast_backend_falls_back_to_native_only_when_ast_grep_absent(monkeypatch):
    """The ONLY place the native tree-sitter backend is now reachable: ast-grep ABSENT plus a
    native-shaped pattern. (There the _get_query >=0.25 fix makes it actually run on CPU.)"""
    from tensor_grep.cli.ast_workflows import _select_ast_backend_for_pattern

    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", _AvailableAstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _UnavailableAstGrepWrapperBackend,
    )

    backend = _select_ast_backend_for_pattern(
        SearchConfig(ast=True, ast_prefer_native=True, lang="python", query_pattern="identifier"),
        "identifier",
        {},
    )

    assert isinstance(backend, _AvailableAstBackend)


def test_main_select_ast_backend_prefers_wrapper_when_ast_grep_available(monkeypatch):
    """Invariant C, the main.py twin of _select_ast_backend_for_pattern (used by tg scan's
    rule loop): wrapper preferred when ast-grep is available, regardless of native availability."""
    from tensor_grep.cli.main import _select_ast_backend_for_pattern as main_select

    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", _AvailableAstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend", AstGrepWrapperBackend
    )

    backend = main_select(
        SearchConfig(ast=True, ast_prefer_native=True, lang="python", query_pattern="identifier"),
        "identifier",
        {},
    )

    assert isinstance(backend, AstGrepWrapperBackend)
    assert not isinstance(backend, _AvailableAstBackend)


def test_main_select_ast_backend_should_reject_selector_pattern_when_wrapper_is_unavailable(
    monkeypatch,
):
    """Drift regression: cli/main.py's `_select_ast_backend_for_pattern` (the copy `tg scan`'s
    rule loop calls) was a hand-duplicated near-copy of cli/ast_workflows.py's version, and it
    dropped the `requires_ast_grep_wrapper` guard (ast_selector/ast_strictness/ast_stdin/glob).
    Without that guard, a NATIVE-shaped pattern (a bare identifier) combined with a wrapper-only
    knob such as `--ast-selector`/`--glob` would silently fall through to the native tree-sitter
    backend instead of refusing -- native has no concept of selector/strictness/stdin/globs and
    would silently ignore them, producing a different (wrong) result set instead of an honest
    error. ast_workflows.py's sibling function already refuses (ConfigurationError) in this exact
    scenario (see test_select_ast_backend_should_reject_wrapper_pattern_when_wrapper_is_unavailable
    just above); main.py's copy must match now that the two share one implementation."""
    from tensor_grep.cli.main import _select_ast_backend_for_pattern as main_select

    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend",
        _AvailableAstBackend,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _UnavailableAstGrepWrapperBackend,
    )

    with pytest.raises(ConfigurationError, match="ast-grep"):
        main_select(
            SearchConfig(
                ast=True,
                ast_prefer_native=True,
                lang="python",
                query_pattern="identifier",
                ast_selector="some_selector",
            ),
            "identifier",
            {},
        )


def test_main_select_ast_backend_delegates_to_ast_workflows_implementation(monkeypatch):
    """Pin the de-duplication: `tg scan`'s `cli.main._select_ast_backend_for_pattern` must be a
    pure forwarding shim onto `cli.ast_workflows._select_ast_backend_for_pattern` -- the single
    implementation `tg run` and `tg scan` now share -- and must carry NO independent classifier
    logic of its own. Proven by monkeypatching the ast_workflows implementation and asserting
    main.py's call reaches it (same args, same return value) rather than some local copy. If a
    future edit re-forks main.py's copy into a standalone function with its own logic, this
    fails immediately instead of waiting for the next silent-wrong-answer report."""
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.main import _select_ast_backend_for_pattern as main_select

    calls = []
    sentinel = object()

    def fake_select(base_config, pattern, backend_cache=None):
        calls.append((base_config, pattern, backend_cache))
        return sentinel

    monkeypatch.setattr(ast_workflows, "_select_ast_backend_for_pattern", fake_select)

    cfg = SearchConfig(ast=True, ast_prefer_native=True, lang="python", query_pattern="identifier")
    result = main_select(cfg, "identifier", {})

    assert result is sentinel
    assert calls == [(cfg, "identifier", {})]


def test_run_command_picks_wrapper_when_ast_grep_available(monkeypatch, tmp_path, capsys):
    """Command-level proof of invariant C: `tg run` selects the ast-grep wrapper (whose
    search_many runs), NOT the native backend, when ast-grep is available -- even for a
    native-shaped pattern. If the router wrongly picked native (_AvailableAstBackend has no
    search()/search_many()) this would raise AttributeError, so a regression fails loudly."""
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", _AvailableAstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend", AstGrepWrapperBackend
    )
    AstGrepWrapperBackend.search_many_calls = 0
    (tmp_path / "a.py").write_text("def hello():\n    return 1\n", encoding="utf-8")

    exit_code = run_command(pattern="identifier", path=str(tmp_path), lang="python")

    captured = capsys.readouterr()
    assert "ast-grep structural matching" in captured.out
    assert AstGrepWrapperBackend.search_many_calls == 1
    assert exit_code == 0


def test_run_command_interactive_apply_should_return_error_when_apply_fails(
    monkeypatch, tmp_path, capsys
):
    from tensor_grep.cli.ast_workflows import run_command

    test_file = tmp_path / "test.py"
    test_file.write_text("def foo():\n    return 1\n", encoding="utf-8")

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            _ = file_paths
            _ = pattern
            _ = config
            return SearchResult(
                matches=[MatchLine(line_number=2, text="    return 1", file=str(test_file))],
                matched_file_paths=[str(test_file)],
                total_files=1,
                total_matches=1,
            )

    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows.execute_rewrite_apply_json",
        lambda **kwargs: ('{"error": {"message": "apply failed"}}', 1),
    )

    exit_code = run_command(
        pattern="return 1",
        path=str(tmp_path),
        rewrite="return 2",
        lang="python",
        interactive=True,
    )

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Error applying rewrite" in captured.err
    assert "return 1" in test_file.read_text(encoding="utf-8")


def test_run_command_should_fall_back_for_unencodable_ast_output(monkeypatch, tmp_path):
    import tensor_grep.cli.ast_workflows as ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            _ = file_paths
            _ = pattern
            _ = config
            return SearchResult(
                matches=[MatchLine(line_number=1, text="def 漢():", file="sample.py")],
                matched_file_paths=["sample.py"],
                total_files=1,
                total_matches=1,
            )

    class _Buffer:
        def __init__(self):
            self.payload = bytearray()

        def write(self, data: bytes) -> int:
            self.payload.extend(data)
            return len(data)

        def flush(self) -> None:
            return None

    class _Cp1252Stdout:
        encoding = "cp1252"

        def __init__(self):
            self.buffer = _Buffer()
            self.text_writes: list[str] = []

        def write(self, text: str) -> int:
            text.encode(self.encoding)
            self.text_writes.append(text)
            return len(text)

        def flush(self) -> None:
            return None

    stdout = _Cp1252Stdout()
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    monkeypatch.setattr(ast_workflows.sys, "stdout", stdout)

    sample = tmp_path / "sample.py"
    sample.write_text("def sample(): pass\n", encoding="utf-8")
    exit_code = run_command("def $FUNC():", path=str(sample), lang="python")

    assert exit_code == 0
    assert any(
        "Executing ast-grep structural matching run..." in chunk for chunk in stdout.text_writes
    )
    assert stdout.buffer.payload.decode("utf-8") == "sample.py:1:def 漢():\n"


def test_run_command_should_escape_unencodable_ast_output_without_binary_buffer(
    monkeypatch, tmp_path
):
    import tensor_grep.cli.ast_workflows as ast_workflows
    from tensor_grep.cli.ast_workflows import run_command
    from tensor_grep.core.result import MatchLine

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            _ = file_paths
            _ = pattern
            _ = config
            return SearchResult(
                matches=[MatchLine(line_number=1, text="def 漢():", file="sample.py")],
                matched_file_paths=["sample.py"],
                total_files=1,
                total_matches=1,
            )

    class _Cp1252TextOnlyStdout:
        encoding = "cp1252"

        def __init__(self):
            self.text_writes: list[str] = []

        def write(self, text: str) -> int:
            text.encode(self.encoding)
            self.text_writes.append(text)
            return len(text)

        def flush(self) -> None:
            return None

    stdout = _Cp1252TextOnlyStdout()
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    monkeypatch.setattr(ast_workflows.sys, "stdout", stdout)

    sample = tmp_path / "sample.py"
    sample.write_text("def sample(): pass\n", encoding="utf-8")
    exit_code = run_command("def $FUNC():", path=str(sample), lang="python")

    assert exit_code == 0
    assert any(
        "Executing ast-grep structural matching run..." in chunk for chunk in stdout.text_writes
    )
    assert "sample.py:1:def \\u6f22():\n" in stdout.text_writes


def test_run_command_files_with_matches_outputs_only_paths(tmp_path, monkeypatch, capsys):
    """Verify AST file-list mode stays quiet and deduplicates matched files."""
    from tensor_grep.cli.ast_workflows import run_command

    first = tmp_path / "first.py"
    second = tmp_path / "second.py"

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            _ = file_paths
            _ = pattern
            _ = config
            return SearchResult(
                matches=[
                    MatchLine(line_number=1, text="class First: pass", file=str(first)),
                    MatchLine(line_number=2, text="class FirstAgain: pass", file=str(first)),
                    MatchLine(line_number=1, text="class Second: pass", file=str(second)),
                ],
                matched_file_paths=[str(first), str(second)],
                total_files=2,
                total_matches=3,
            )

    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )

    exit_code = run_command(
        pattern="class $NAME: $$$BODY",
        path=str(tmp_path),
        lang="python",
        files_with_matches=True,
    )

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines() == [str(first), str(second)]


def test_run_command_returns_one_when_read_only_ast_has_no_matches(monkeypatch, capsys):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            _ = file_paths
            _ = pattern
            _ = config
            return SearchResult(matches=[], matched_file_paths=[], total_files=1, total_matches=0)

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )

    exit_code = run_command("calculateTotal($$$)", path=".", lang="js")

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Executing ast-grep structural matching run..." in captured.out


@pytest.mark.skipif(
    not RealAstGrepWrapperBackend().is_available(),
    reason="requires ast-grep binary",
)
def test_run_command_matches_javascript_call_pattern(tmp_path, capsys):
    from tensor_grep.cli.ast_workflows import run_command

    source = tmp_path / "app.js"
    source.write_text(
        "function calculateTotal(items) {\n"
        "  return items.length;\n"
        "}\n"
        "const total = calculateTotal(items);\n",
        encoding="utf-8",
    )

    exit_code = run_command("calculateTotal($$$)", path=str(tmp_path), lang="js")

    assert exit_code == 0
    assert "calculateTotal(items)" in capsys.readouterr().out


def test_run_command_should_force_wrapper_for_ast_grep_semantic_options(monkeypatch):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    seen: dict[str, object] = {}

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            seen["file_paths"] = file_paths
            seen["pattern"] = pattern
            seen["config"] = config
            return SearchResult(matches=[], matched_file_paths=[], total_files=0, total_matches=0)

    def fake_select(config, pattern):
        seen["selected_config"] = config
        seen["selected_pattern"] = pattern
        return AstGrepWrapperBackend()

    monkeypatch.setattr(ast_workflows, "_select_ast_backend_for_pattern", fake_select)

    exit_code = run_command(
        pattern="print($A)",
        path="src",
        lang="python",
        selector="call",
        strictness="relaxed",
        globs=["*.py", "!generated/**"],
        json_mode=True,
    )

    assert exit_code == 1
    config = seen["config"]
    assert config.ast_prefer_native is False
    assert config.ast_selector == "call"
    assert config.ast_strictness == "relaxed"
    assert config.glob == ["*.py", "!generated/**"]
    assert seen["file_paths"] == ["src"]


def test_run_command_should_forward_stdin_without_default_path(monkeypatch):
    import io

    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    seen: dict[str, object] = {}

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            seen["file_paths"] = file_paths
            seen["pattern"] = pattern
            seen["config"] = config
            return SearchResult(matches=[], matched_file_paths=[], total_files=0, total_matches=0)

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    monkeypatch.setattr(ast_workflows.sys, "stdin", io.StringIO("print('hello')\n"))

    exit_code = run_command(
        pattern="print($A)",
        lang="python",
        stdin=True,
        json_mode=True,
    )

    assert exit_code == 1
    config = seen["config"]
    assert seen["file_paths"] == []
    assert config.ast_stdin is True
    assert config.ast_stdin_input == "print('hello')\n"
    assert config.lang == "python"


def test_run_command_should_reject_stdin_files_with_matches(capsys):
    from tensor_grep.cli.ast_workflows import run_command

    exit_code = run_command(
        pattern="print($A)",
        lang="python",
        stdin=True,
        files_with_matches=True,
    )

    assert exit_code == 1
    assert "--stdin cannot be combined with --files-with-matches" in capsys.readouterr().err


def test_run_command_should_reject_files_with_matches_json(capsys):
    from tensor_grep.cli.ast_workflows import run_command

    exit_code = run_command(
        pattern="print($A)",
        lang="python",
        files_with_matches=True,
        json_mode=True,
    )

    assert exit_code == 1
    assert "--files-with-matches is a read-only text output mode" in capsys.readouterr().err


def test_run_command_should_reject_ast_grep_semantic_options_for_rewrites(capsys):
    from tensor_grep.cli.ast_workflows import run_command

    exit_code = run_command(
        pattern="print($A)",
        rewrite="logger.info($A)",
        selector="call",
    )

    assert exit_code == 1
    assert "ast-grep semantic run options are read-only" in capsys.readouterr().err


def test_ast_workflow_entry_accepts_ast_grep_pattern_option(monkeypatch):
    """Verify the lightweight workflow parser accepts `run --pattern`, like ast-grep."""
    from tensor_grep.cli import ast_workflows

    seen: dict[str, object] = {}

    def fake_run_command(pattern: str, path: str | None = None, **kwargs: object) -> int:
        seen["pattern"] = pattern
        seen["path"] = path
        seen["kwargs"] = kwargs
        return 0

    monkeypatch.setattr(ast_workflows, "run_command", fake_run_command)

    with pytest.raises(SystemExit) as raised:
        ast_workflows.main_entry([
            "run",
            "--pattern",
            "class $NAME: $$$BODY",
            "--files-with-matches",
            "src",
            "--lang",
            "python",
        ])

    assert raised.value.code == 0
    assert seen["pattern"] == "class $NAME: $$$BODY"
    assert seen["path"] == "src"
    assert seen["kwargs"]["files_with_matches"] is True


def test_ast_workflow_entry_accepts_ast_grep_semantic_run_options(monkeypatch):
    """Verify the lightweight workflow parser accepts supported ast-grep run options."""
    from tensor_grep.cli import ast_workflows

    seen: dict[str, object] = {}

    def fake_run_command(pattern: str, path: str | None = None, **kwargs: object) -> int:
        seen["pattern"] = pattern
        seen["path"] = path
        seen["kwargs"] = kwargs
        return 0

    monkeypatch.setattr(ast_workflows, "run_command", fake_run_command)

    with pytest.raises(SystemExit) as raised:
        ast_workflows.main_entry([
            "run",
            "--pattern",
            "print($A)",
            "--selector",
            "call",
            "--strictness",
            "relaxed",
            "--globs",
            "*.py",
            "--stdin",
            "--lang",
            "python",
        ])

    assert raised.value.code == 0
    assert seen["pattern"] == "print($A)"
    assert seen["path"] is None
    assert seen["kwargs"]["selector"] == "call"
    assert seen["kwargs"]["strictness"] == "relaxed"
    assert seen["kwargs"]["globs"] == ["*.py"]
    assert seen["kwargs"]["stdin"] is True


def test_typer_run_rejects_existing_path_with_semantic_options_without_pattern(tmp_path):
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    project = tmp_path / "src"
    project.mkdir()

    result = CliRunner().invoke(app, ["run", "--selector", "call", str(project), "--json"])

    assert result.exit_code == 2
    assert "require --pattern <PATTERN> before PATH" in result.output
    assert "Traceback" not in result.output


# ---------------------------------------------------------------------------
# tg run zero-match remediation (default text / --files-with-matches / --json).
# ---------------------------------------------------------------------------


class _ZeroMatchAstGrepWrapperBackend:
    def search_many(self, file_paths, pattern, config=None) -> SearchResult:
        _ = file_paths
        _ = pattern
        _ = config
        return SearchResult(matches=[], matched_file_paths=[], total_files=0, total_matches=0)


# run_command dispatches on `type(backend).__name__ == "AstGrepWrapperBackend"` (it checks the
# STRING name, not isinstance), so these test doubles must be renamed to match -- the same
# pattern the file already uses for `ErroringAstGrepWrapperBackend` above.
_ZeroMatchAstGrepWrapperBackend.__name__ = "AstGrepWrapperBackend"


class _OneMatchAstGrepWrapperBackend:
    def search_many(self, file_paths, pattern, config=None) -> SearchResult:
        _ = file_paths
        _ = pattern
        _ = config
        return SearchResult(
            matches=[MatchLine(line_number=1, text="def hello(): pass", file="a.py")],
            matched_file_paths=["a.py"],
            total_files=1,
            total_matches=1,
        )


_OneMatchAstGrepWrapperBackend.__name__ = "AstGrepWrapperBackend"


def test_run_command_emits_remediation_on_stderr_for_default_text_zero_matches(monkeypatch, capsys):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: _ZeroMatchAstGrepWrapperBackend(),
    )

    exit_code = run_command("nonexistent_call($$$)", path=".", lang="python")

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "tg ast-info" in captured.err
    assert "$NAME" in captured.err
    # stdout must stay whatever the ripgrep formatter emits for zero matches -- the hint
    # itself belongs on stderr only.
    assert "tg ast-info" not in captured.out


def test_run_command_emits_remediation_on_stderr_for_files_with_matches_zero_matches(
    monkeypatch, capsys
):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: _ZeroMatchAstGrepWrapperBackend(),
    )

    exit_code = run_command(
        "nonexistent_call($$$)", path=".", lang="python", files_with_matches=True
    )

    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "tg ast-info" in captured.err


def test_run_command_json_mode_adds_additive_remediation_on_zero_matches(monkeypatch, capsys):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: _ZeroMatchAstGrepWrapperBackend(),
    )

    exit_code = run_command("nonexistent_call($$$)", path=".", lang="python", json_mode=True)

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    # Existing envelope/schema keys must be byte-identical to before this change.
    assert payload["version"] == 1
    assert payload["schema_version"] == 1
    assert payload["mode"] == "search"
    assert payload["total_matches"] == 0
    assert payload["routing_backend"] == "AstGrepWrapperBackend"
    assert payload["routing_reason"] == "ast"
    assert payload["sidecar_used"] is False
    assert payload["query"] == "nonexistent_call($$$)"
    assert payload["matches"] == []
    # New additive key only.
    assert "hints" in payload["remediation"]
    assert any("tg ast-info" in hint for hint in payload["remediation"]["hints"])


def test_run_command_does_not_emit_remediation_when_matches_found(monkeypatch, capsys):
    """NEGATIVE: a matching pattern must exit 0 and never emit the zero-match remediation."""
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: _OneMatchAstGrepWrapperBackend(),
    )

    exit_code = run_command("def $NAME():", path=".", lang="python")

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "tg ast-info" not in captured.err
    assert "tg ast-info" not in captured.out


def test_run_command_does_not_emit_remediation_json_when_matches_found(monkeypatch, capsys):
    """NEGATIVE (--json): a matching pattern must not carry a "remediation" key at all."""
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: _OneMatchAstGrepWrapperBackend(),
    )

    exit_code = run_command("def $NAME():", path=".", lang="python", json_mode=True)

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "remediation" not in payload


def test_run_command_remediation_flags_missing_metavariable(monkeypatch, capsys):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: _ZeroMatchAstGrepWrapperBackend(),
    )

    exit_code = run_command("plain_identifier", path=".", lang="python")

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "metavariable" in captured.err
    assert "$NAME" in captured.err


def test_run_command_remediation_flags_missing_lang(monkeypatch, capsys):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: _ZeroMatchAstGrepWrapperBackend(),
    )

    exit_code = run_command("def $NAME():", path=".")

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "--lang" in captured.err


def test_scan_command_never_emits_run_remediation_on_zero_matches(monkeypatch, tmp_path, capsys):
    """`tg scan` finding 0 matches is a clean pass (exit 0); the (b) `tg run` zero-match
    remediation hook must never fire there -- it is scoped to `tg run` only."""
    from tensor_grep.cli.ast_workflows import scan_command

    class ZeroMatchAstGrepWrapperBackend:
        def is_available(self):
            return True

        def search_project(self, root_path, config_path):
            _ = root_path
            _ = config_path
            return {
                "no-match-rule": SearchResult(
                    matches=[], matched_file_paths=[], total_files=0, total_matches=0
                )
            }

    ZeroMatchAstGrepWrapperBackend.__name__ = "AstGrepWrapperBackend"

    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", AstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        ZeroMatchAstGrepWrapperBackend,
    )

    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs:\n  - rules\nlanguage: python\n", encoding="utf-8"
    )
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "no_match.yml").write_text(
        "id: no-match-rule\nlanguage: python\nrule:\n  pattern: NEVER_PRESENT\n",
        encoding="utf-8",
    )
    (tmp_path / "a.py").write_text("print('clean')\n", encoding="utf-8")

    exit_code = scan_command(str(tmp_path / "sgconfig.yml"))

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "tg ast-info" not in captured.out
    assert "tg ast-info" not in captured.err


def test_scan_command_source_never_calls_run_remediation_helper():
    """Structural guardrail: (b)'s `_emit_ast_run_remediation` is `tg run`-only wiring;
    `scan_command`'s source must never reference it, so a future edit can't accidentally wire
    a 0-finding-scan-is-a-failure behavior into `tg scan`."""
    import inspect

    from tensor_grep.cli.ast_workflows import scan_command

    assert "_emit_ast_run_remediation" not in inspect.getsource(scan_command)


# ---------------------------------------------------------------------------
# honest error when a $-metavariable pattern needs ast-grep but `sg` is absent.
# ---------------------------------------------------------------------------


def test_run_command_reports_configuration_error_without_traceback(monkeypatch, capsys):
    """(a) Honest-error mirror of Task #166's main.py ConfigurationError handler: a
    wrapper-shaped ($) pattern with no usable ast-grep/native backend must surface a clean
    stderr message + exit 2, never an uncaught ConfigurationError traceback."""
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", AstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _UnavailableAstGrepWrapperBackend,
    )

    exit_code = run_command(pattern="$NAME", path=".", lang="python")

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Traceback" not in captured.err
    assert "Error:" in captured.err
    assert "sg" in captured.err.lower() or "ast-grep" in captured.err.lower()


def test_run_command_reports_configuration_error_as_additive_json_payload(monkeypatch, capsys):
    from tensor_grep.cli.ast_workflows import run_command

    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", AstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _UnavailableAstGrepWrapperBackend,
    )

    exit_code = run_command(pattern="$NAME", path=".", lang="python", json_mode=True)

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Traceback" not in captured.err
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "configuration_error"
    assert payload["version"] == 1
    assert payload["schema_version"] == 1


def test_run_command_does_not_swallow_unrelated_exceptions_from_backend_selection(monkeypatch):
    """Only ConfigurationError is caught -- a genuinely unexpected exception must still
    surface loudly instead of being silently mapped to exit 2."""
    from tensor_grep.cli import ast_workflows
    from tensor_grep.cli.ast_workflows import run_command

    def _boom(config, pattern):
        raise RuntimeError("boom - not a ConfigurationError")

    monkeypatch.setattr(ast_workflows, "_select_ast_backend_for_pattern", _boom)

    with pytest.raises(RuntimeError, match="boom - not a ConfigurationError"):
        run_command(pattern="$NAME", path=".", lang="python")


@pytest.mark.skipif(
    not RealAstGrepWrapperBackend().is_available(),
    reason="requires ast-grep binary",
)
def test_run_command_metavariable_pattern_still_matches_when_sg_present(tmp_path, capsys):
    """Regression: the honest-error path for (a) must not break the sg-present passthrough --
    a $-metavariable pattern still matches normally when a real `sg` binary is on PATH."""
    from tensor_grep.cli.ast_workflows import run_command

    source = tmp_path / "sample.py"
    source.write_text("def hello(a, b):\n    return a + b\n", encoding="utf-8")

    exit_code = run_command("def $NAME($$$ARGS)", path=str(tmp_path), lang="python")

    assert exit_code == 0
    assert "def hello(a, b)" in capsys.readouterr().out
