"""Off Windows, `--checkpoint` with a native ``tg`` is refused before any plan or prompt."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows creates the checkpoint")

_MESSAGE = "run `tg checkpoint create` first, then repeat without --checkpoint"
_ENTRY = (
    "import sys; from tensor_grep.cli.ast_workflows import main_entry; main_entry(sys.argv[1:])"
)


def _run(
    tmp_path: Path, mode: str, extra_env: dict[str, str], extra: list[str] | None = None
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "app.py").write_text("f(1)\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "TG_MCP_TG_BINARY"}
    env.update(extra_env)
    argv = [
        "run",
        "--lang",
        "python",
        "--rewrite",
        "g($A)",
        mode,
        "--checkpoint",
        *(extra or []),
        "f($A)",
        ".",
    ]
    return subprocess.run(
        [sys.executable, "-c", _ENTRY, *argv],
        cwd=tmp_path,
        env=env,
        input="y\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )


@pytest.mark.parametrize("mode", ["--interactive", "--apply"])
def test_checkpoint_is_refused_before_any_prompt(tmp_path: Path, mode: str) -> None:
    # Any existing file stands for a native tg: it must not be started.
    result = _run(tmp_path, mode, {"TG_NATIVE_TG_BINARY": sys.executable})

    assert result.returncode == 2, result.stderr
    assert _MESSAGE in result.stderr
    assert "Apply rewrite" not in result.stdout
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "f(1)\n"


def test_without_a_native_tg_checkpoint_is_not_refused(tmp_path: Path) -> None:
    result = _run(tmp_path, "--apply", {"TG_DISABLE_NATIVE_TG": "1"})

    assert _MESSAGE not in result.stderr


def test_a_manifest_that_could_not_name_the_checkpoint_is_refused(tmp_path: Path) -> None:
    extra = ["--policy", "policy.json", "--audit-manifest", "manifest.json"]
    result = _run(tmp_path, "--apply", {"TG_NATIVE_TG_BINARY": sys.executable}, extra)

    assert result.returncode == 2, result.stderr
    assert "cannot record a --checkpoint" in result.stderr
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "f(1)\n"
    assert not (tmp_path / "manifest.json").exists()
