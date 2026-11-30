from tensor_grep.cli.main import (
    _candidate_versions_from_pip_index_output,
    _candidate_versions_from_pypi_json,
    _candidate_versions_from_pypi_simple_index,
    _highest_tensor_grep_version,
)


def test_upgrade_latest_version_candidates_skip_yanked_pypi_releases():
    payload = {
        "info": {"version": "0.34.0"},
        "releases": {
            "0.32.0": [{"yanked": False}],
            "0.33.0": [{"yanked": False}],
            "0.34.0": [{"yanked": True}],
        },
    }
    simple_index = """
    <a href="tensor_grep-0.33.0-py3-none-any.whl">tensor_grep-0.33.0-py3-none-any.whl</a>
    <a href="tensor_grep-0.34.0-py3-none-any.whl" data-yanked="bad release">tensor_grep-0.34.0-py3-none-any.whl</a>
    """

    candidates = [
        *_candidate_versions_from_pypi_json(payload),
        *_candidate_versions_from_pypi_simple_index(simple_index),
    ]

    assert _highest_tensor_grep_version(candidates) == "0.33.0"


def test_upgrade_latest_version_candidates_include_pip_index_output():
    pip_output = """
    tensor-grep (0.34.0)
    Available versions: 0.34.0, 0.33.0, 0.32.0
      INSTALLED: 0.32.0
      LATEST:    0.34.0
    """

    assert (
        _highest_tensor_grep_version(_candidate_versions_from_pip_index_output(pip_output))
        == "0.34.0"
    )
