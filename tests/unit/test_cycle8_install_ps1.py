import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALL_PS1 = ROOT / "scripts" / "install.ps1"


def _extract_gpu_detection_block(content: str) -> str:
    start_marker = "# 2. Detect GPU Configuration"
    end_marker = "# 3. Create Isolated Environment"
    start = content.index(start_marker)
    end = content.index(end_marker, start)
    return content[start:end]


def test_install_ps1_uses_cim_instead_of_wmi_for_gpu_detection():
    raw = INSTALL_PS1.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    content = raw.decode("utf-8")

    assert "Get-WmiObject" not in content
    assert "Get-CimInstance" in content
    assert "Win32_VideoController" in content
    assert '$hardwareFlag -eq "nvidia"' not in content


@pytest.mark.parametrize("shell_name", ["pwsh", "powershell"])
@pytest.mark.parametrize(
    ("mock_body", "expected_flag", "expected_index_url"),
    [
        (
            '[pscustomobject]@{ Name = "NVIDIA GeForce RTX 4090" }',
            "nvidia",
            "https://download.pytorch.org/whl/cu128",
        ),
        (
            '@([pscustomobject]@{ Name = "Intel(R) UHD Graphics" }, [pscustomobject]@{ Name = "NVIDIA RTX 4080" })',
            "nvidia",
            "https://download.pytorch.org/whl/cu128",
        ),
        (
            '[pscustomobject]@{ Name = "AMD Radeon RX 7900 XTX" }',
            "cpu",
            "",
        ),
        (
            "@()",
            "cpu",
            "",
        ),
        (
            "$null",
            "cpu",
            "",
        ),
        (
            'throw [System.RuntimeException]::new("CIM service unavailable")',
            "cpu",
            "",
        ),
    ],
)
def test_install_ps1_hardware_detection_block_behaves_under_powershell(
    tmp_path: Path,
    shell_name: str,
    mock_body: str,
    expected_flag: str,
    expected_index_url: str,
):
    shell_bin = shutil.which(shell_name)
    if not shell_bin:
        pytest.skip(f"{shell_name} not installed")

    content = INSTALL_PS1.read_text(encoding="utf-8")
    detection_block = _extract_gpu_detection_block(content)

    harness = tmp_path / f"detect_gpu_harness_{shell_name}.ps1"
    harness.write_text(
        "\n".join([
            '$ErrorActionPreference = "Stop"',
            "function Get-CimInstance {",
            "    param([string]$ClassName)",
            f"    {mock_body}",
            "}",
            detection_block,
            "[pscustomobject]@{",
            "    hardwareFlag = $hardwareFlag",
            "    indexUrl = $indexUrl",
            "} | ConvertTo-Json -Compress",
        ]),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            shell_bin,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(harness),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"{shell_name} failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    json_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    assert json_lines, f"Expected JSON summary from harness, got:\n{proc.stdout}"
    payload = json.loads(json_lines[-1])
    assert payload["hardwareFlag"] == expected_flag
    assert payload["indexUrl"] == expected_index_url


@pytest.mark.parametrize("shell_name", ["pwsh", "powershell"])
def test_install_ps1_hardware_detection_runs_unmocked_under_powershell_on_windows(
    tmp_path: Path,
    shell_name: str,
):
    if sys.platform != "win32":
        pytest.skip("Win32_VideoController CIM probe is Windows-only")
    shell_bin = shutil.which(shell_name)
    if not shell_bin:
        pytest.skip(f"{shell_name} not installed")

    content = INSTALL_PS1.read_text(encoding="utf-8")
    detection_block = _extract_gpu_detection_block(content)

    harness = tmp_path / f"detect_gpu_live_{shell_name}.ps1"
    harness.write_text(
        "\n".join([
            '$ErrorActionPreference = "Stop"',
            detection_block,
            "[pscustomobject]@{",
            "    hardwareFlag = $hardwareFlag",
            "    indexUrl = $indexUrl",
            "} | ConvertTo-Json -Compress",
        ]),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            shell_bin,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(harness),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"{shell_name} live probe failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    json_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    assert json_lines, f"Expected JSON summary from live probe, got:\n{proc.stdout}"
    payload = json.loads(json_lines[-1])
    assert payload["hardwareFlag"] in {"cpu", "nvidia"}
