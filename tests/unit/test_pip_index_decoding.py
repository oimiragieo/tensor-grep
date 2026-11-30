from __future__ import annotations

import sys

import pytest

from tensor_grep.cli import freshness_process, native_frontdoor
from tensor_grep.cli.pip_isolation import is_config_blind_pip_command


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        (b"tensor-grep (1.2.3)\n", b"warning\n", ["1.2.3"]),
        (b"", b"tensor-grep (1.2.3)\n", ["1.2.3"]),
        (b"tensor-grep (1.2\xff.3)\n", b"", []),
        (b"Available versions: 1.2\xff.3\n", b"", []),
        (b"tensor-grep (1.2.3)\n", b"warning\xff", []),
        (None, None, []),
    ],
)
def test_pip_index_version_streams_are_strict(
    monkeypatch: pytest.MonkeyPatch,
    stdout: bytes | None,
    stderr: bytes | None,
    expected: list[str],
) -> None:
    calls: list[list[str]] = []

    def capture(
        command: list[str], *, timeout_seconds: float, env: dict[str, str]
    ) -> tuple[bytes | None, bytes | None]:
        calls.append(command)
        assert command[0] == sys.executable
        assert is_config_blind_pip_command(command)
        assert command[6:] == [
            "index",
            "versions",
            "tensor-grep",
            "--no-cache-dir",
            "--index-url",
            "https://pypi.org/simple",
        ]
        assert timeout_seconds == 2.5
        assert set(env) <= {"PATH", "SystemRoot", "WINDIR"}
        return stdout, stderr

    monkeypatch.setattr(native_frontdoor, "_capture_freshness_probe", capture)
    assert native_frontdoor._candidate_versions_from_pip_index(2.5) == expected
    assert len(calls) == 1


@pytest.mark.parametrize("returncode", [0, 7])
def test_pip_index_keeps_completed_output_from_contained_child(
    monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    calls: list[list[str]] = []

    def capture(
        command: list[str], *, timeout_seconds: float, env: dict[str, str]
    ) -> tuple[bytes, bytes]:
        calls.append(command)
        assert is_config_blind_pip_command(command)
        assert command[6:8] == ["index", "versions"]
        assert timeout_seconds == 5
        return freshness_process.capture_probe(
            [
                sys.executable,
                "-c",
                "import sys; print('tensor-grep (1.2.3)', flush=True); "
                "print('warning', file=sys.stderr, flush=True); "
                f"sys.exit({returncode})",
            ],
            timeout_seconds=timeout_seconds,
            env=env,
        )

    monkeypatch.setattr(native_frontdoor, "_capture_freshness_probe", capture)
    assert native_frontdoor._candidate_versions_from_pip_index(5) == ["1.2.3"]
    assert len(calls) == 1


def test_official_pypi_probes_drop_hostile_index_proxy_ca_and_openssl_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    blocked = {
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_CONFIG_FILE",
        "UV_INDEX_URL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "OPENSSL_CONF",
        "OPENSSL_CONF_INCLUDE",
        "OPENSSL_ENGINES",
        "OPENSSL_MODULES",
    }
    for name in blocked:
        monkeypatch.setenv(name, str(tmp_path / f"hostile-{name.lower()}"))
    seen: list[tuple[list[str], dict[str, str]]] = []

    def capture(command, *, timeout_seconds, env):
        del timeout_seconds
        seen.append((command, env))
        if is_config_blind_pip_command(command):
            return b"tensor-grep (1.2.3)\n", b""
        return b'{"stage":"json-index","version":"1.2.3"}\n', b""

    monkeypatch.setattr(native_frontdoor, "_capture_freshness_probe", capture)

    assert native_frontdoor._candidate_versions_from_pip_index(1) == ["1.2.3"]
    assert native_frontdoor._candidate_versions_from_pypi_indices(1, {}) == ["1.2.3"]
    assert all(blocked.isdisjoint(environment) for _, environment in seen)
    assert "--isolated" in seen[0][0]
    assert seen[0][0][-2:] == ["--index-url", "https://pypi.org/simple"]
