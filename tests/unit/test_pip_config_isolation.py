import subprocess
import sys
import types

import pytest

from tensor_grep.cli.pip_isolation import (
    _CONFIG_BLIND_PIP_PROGRAM,
    config_blind_pip_command,
    is_config_blind_pip_command,
)


def test_config_blind_pip_bootstrap_ignores_global_and_site_configuration(monkeypatch):
    observed: list[object] = []

    class Configuration:
        def iter_config_files(self):
            return iter([
                ("GLOBAL", ["attacker-global/pip.ini"]),
                ("SITE", ["attacker-venv/pip.ini"]),
            ])

    configuration = types.ModuleType("pip._internal.configuration")
    configuration.Configuration = Configuration  # type: ignore[attr-defined]
    configuration.OVERRIDE_ORDER = (  # type: ignore[attr-defined]
        "global",
        "user",
        "site",
        "env",
        "env-var",
    )
    network_session = types.ModuleType("pip._internal.network.session")

    class PipSession:
        def __init__(self):
            self.trust_env = True

    network_session.PipSession = PipSession  # type: ignore[attr-defined]
    cli_main = types.ModuleType("pip._internal.cli.main")

    def main(arguments):
        observed.extend(Configuration().iter_config_files())
        observed.append({"trust_env": PipSession().trust_env})
        observed.append(arguments)
        return 0

    cli_main.main = main  # type: ignore[attr-defined]
    modules = {
        "pip": types.ModuleType("pip"),
        "pip._internal": types.ModuleType("pip._internal"),
        "pip._internal.configuration": configuration,
        "pip._internal.network": types.ModuleType("pip._internal.network"),
        "pip._internal.network.session": network_session,
        "pip._internal.cli": types.ModuleType("pip._internal.cli"),
        "pip._internal.cli.main": cli_main,
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(sys, "argv", ["pip-bootstrap", "install", "tensor-grep"])

    with pytest.raises(SystemExit) as caught:
        exec(_CONFIG_BLIND_PIP_PROGRAM, {"__name__": "__main__"})

    assert caught.value.code == 0
    assert observed == [
        ("global", []),
        ("user", []),
        ("site", []),
        ("env", []),
        ("env-var", []),
        {"trust_env": False},
        ["install", "tensor-grep"],
    ]


def test_config_blind_pip_bootstrap_runs_installed_pip():
    pytest.importorskip("pip")

    result = subprocess.run(
        config_blind_pip_command(sys.executable, ["--version"]),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("pip ")


def test_config_blind_pip_command_uses_exact_audited_bootstrap():
    command = config_blind_pip_command(
        "C:/managed/python.exe",
        ["install", "--index-url", "https://pypi.org/simple", "tensor-grep==1.2.3"],
    )

    assert is_config_blind_pip_command(command)
    assert command[0] == "C:/managed/python.exe"
    assert command[4:7] == ["--isolated", "--no-input", "install"]
    assert "https://pypi.org/simple" in command
    assert "attacker" not in " ".join(command)
