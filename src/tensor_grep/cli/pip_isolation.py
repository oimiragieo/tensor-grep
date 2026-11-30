"""Build pip commands that cannot load machine, user, or environment config files."""

from __future__ import annotations

import os
from collections.abc import Sequence

_CONFIG_BLIND_PIP_PROGRAM = r"""
import sys

try:
    from pip._internal.configuration import Configuration, OVERRIDE_ORDER
    from pip._internal.network.session import PipSession
except ModuleNotFoundError as exc:
    if exc.name == "pip" or (exc.name or "").startswith("pip."):
        sys.stderr.write("No module named pip\n")
        raise SystemExit(1)
    raise

# pip's --isolated flag skips user config and PIP_* variables, but deliberately retains
# GLOBAL and SITE config.  Installer authority must not come from either location.
Configuration.iter_config_files = lambda self: iter(
    (variant, []) for variant in OVERRIDE_ORDER
)

# Requests otherwise falls back to the current user's Windows registry proxy and ambient
# CA-bundle settings even when every proxy/config environment variable is absent.
_pip_session_init = PipSession.__init__
def _config_blind_session_init(self, *args, **kwargs):
    _pip_session_init(self, *args, **kwargs)
    self.trust_env = False
PipSession.__init__ = _config_blind_session_init

from pip._internal.cli.main import main

raise SystemExit(main(sys.argv[1:]))
""".strip()


def config_blind_pip_command(
    python_executable: str | os.PathLike[str], arguments: Sequence[str]
) -> list[str]:
    """Return an isolated pip argv whose bootstrap disables every config-file tier."""
    return [
        os.fspath(python_executable),
        "-I",
        "-c",
        _CONFIG_BLIND_PIP_PROGRAM,
        "--isolated",
        "--no-input",
        *arguments,
    ]


def is_config_blind_pip_command(command: Sequence[str]) -> bool:
    """Recognize only commands constructed from the exact audited bootstrap."""
    return (
        len(command) >= 6
        and command[1:4] == ["-I", "-c", _CONFIG_BLIND_PIP_PROGRAM]
        and command[4:6] == ["--isolated", "--no-input"]
    )
