import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _read_script(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_install_ps1_should_restore_original_directory_in_finally_block():
    content = _read_script("scripts/install.ps1")
    assert "$originalPath = (Get-Location).Path" in content
    assert "finally {" in content
    assert "Set-Location -Path $originalPath" in content


def test_install_sh_should_capture_original_directory_and_restore_on_exit():
    content = _read_script("scripts/install.sh")
    assert 'ORIGINAL_DIR="$(pwd)"' in content
    assert "trap restore_original_dir EXIT" in content
    assert 'cd "$ORIGINAL_DIR"' in content
    assert 'echo "Returned to original directory: $ORIGINAL_DIR"' in content


def test_install_ps1_should_target_native_frontdoor_instead_of_venv_console_script():
    content = _read_script("scripts/install.ps1")

    assert any(
        marker in content
        for marker in (
            'New-Item -ItemType Directory -Path "$installDir\\bin"',
            'New-Item -ItemType Directory -Path (Join-Path $installDir "bin")',
            "New-Item -ItemType Directory -Path $stagingFrontdoorDir -Force",
            'Set-Alias -Name tg -Value "$installDir\\bin\\tg.exe" -Scope Global',
        )
    )
    assert r"$installDir\.venv\Scripts\tg.exe" not in content


def test_install_ps1_should_download_release_native_frontdoor_and_configure_sidecar():
    content = _read_script("scripts/install.ps1")

    assert "tg-windows-amd64-cpu.exe" in content
    assert (
        "https://github.com/oimiragieo/tensor-grep/releases/download/v$installedVersion" in content
    )
    assert '$nativeFrontdoorPath = Join-Path $frontdoorDir "tg.exe"' in content
    assert "$env:TG_SIDECAR_PYTHON" in content
    assert "$env:TG_NATIVE_TG_BINARY" in content
    assert 'set "TG_SIDECAR_PYTHON=' in content
    assert 'set "TG_NATIVE_TG_BINARY=' in content
    assert "Remove-Item -LiteralPath $nativeFrontdoorPath -Force" in content


def test_install_ps1_should_require_opt_in_nvidia_native_frontdoor_with_cpu_fallback():
    content = _read_script("scripts/install.ps1")

    assert "TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR" in content
    assert "TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR" in content
    assert "TG_NATIVE_FRONTDOOR_FLAVOR" in content
    assert "tg-windows-amd64-nvidia.exe" in content
    assert (
        '$requestedFlavor = if ($requestedFlavor) { $requestedFlavor.ToLowerInvariant() } else { "cpu" }'
        in content
    )
    assert '$requestedFlavor -eq "auto"' not in content
    assert '$hardwareFlag -eq "nvidia"' not in content
    assert "Falling back to CPU native tg front-door asset" in content
    assert "asset flavor" in content
    assert "GPU promotion" not in content


def test_install_ps1_should_write_native_frontdoor_metadata():
    content = _read_script("scripts/install.ps1")

    assert '"tg-native-metadata.json"' in content
    assert "tensor_grep_native_frontdoor_metadata" in content
    assert "asset_flavor" in content
    assert "requested_asset_flavor" in content
    assert "asset_name" in content
    assert "$script:TensorGrepNativeFrontdoorAssetName" in content
    assert "Write-Utf8NoBomFile -Path $stagingNativeMetadataPath" in content
    assert content.index("Write-Utf8NoBomFile -Path $stagingNativeMetadataPath") < content.index(
        "Commit-StagedManagedInstall `"
    )


def test_install_ps1_should_fail_fast_when_native_install_steps_fail():
    content = _read_script("scripts/install.ps1")

    assert "function Invoke-CheckedNativeCommand" in content
    assert "if ($LASTEXITCODE -ne 0)" in content
    assert 'Invoke-CheckedNativeCommand -Description "Create managed Python environment"' in content
    assert 'Invoke-CheckedNativeCommand -Description "Install tensor-grep package"' in content
    assert 'Invoke-CheckedNativeCommand -Description "Install AST runtime grammars"' in content
    assert content.index(
        'Invoke-CheckedNativeCommand -Description "Install AST runtime grammars"'
    ) < content.index("Commit-StagedManagedInstall `")


def test_install_ps1_should_write_frontdoor_inside_staging_before_swap():
    content = _read_script("scripts/install.ps1")

    assert '$stagingFrontdoorDir = Join-Path $stagingInstallDir "bin"' in content
    assert "$stagingFrontdoorCmdPath" in content
    assert "$stagingFrontdoorPs1Path" in content
    assert "$stagingFrontdoorBashPath" in content
    assert "Write-AsciiFile -Path $stagingFrontdoorCmdPath" in content
    assert "Write-Utf8NoBomFile -Path $stagingFrontdoorPs1Path" in content
    assert "Write-BashFile -Path $stagingFrontdoorBashPath" in content
    staged_frontdoor_write_index = content.index("Write-BashFile -Path $stagingFrontdoorBashPath")
    assert staged_frontdoor_write_index < content.index(
        "Commit-StagedManagedInstall `", staged_frontdoor_write_index
    )


def test_install_ps1_should_refresh_managed_lsp_providers_via_frontdoor():
    content = _read_script("scripts/install.ps1")

    assert "Installing managed external LSP providers" in content
    assert "$lspRaw = & $frontdoorCmdPath lsp-setup --json 2>$null" in content
    assert "ConvertFrom-Json" in content
    assert (
        "Managed external LSPs ready: $($summary.available_count)/$($summary.total_count)"
        in content
    )
    assert "Managed external LSP provider setup failed; run 'tg lsp-setup' manually." in content


def test_install_ps1_should_prepend_native_frontdoor_ahead_of_cmd_shim_dirs():
    content = _read_script("scripts/install.ps1")

    assert "$managedPathDirs = @($frontdoorDir) + $shimDirs" in content
    assert (
        "$userPathParts = @($managedPathDirs + "
        "($userPathParts | Where-Object { $managedPathDirs -notcontains $_ }))"
    ) in content
    assert "$currentPathParts = @($managedPathDirs + " in content
    assert "$env:Path = ($currentPathParts -join ';')" in content
    assert '"$userPath;$shimDir"' not in content
    assert '"$env:Path;$shimDir"' not in content


def test_install_ps1_should_scan_earlier_path_entries_for_stale_tg_launchers():
    content = _read_script("scripts/install.ps1")

    assert "Remove-StalePathLauncher" in content
    assert "Test-TensorGrepLauncher" in content
    assert 'StartsWith("tg ")' in content
    assert 'Invoke-BridgeVersionProbe -ExecutablePath $CandidatePath -Arguments "--help"' in content
    assert '$helpText -match "tensor-grep"' in content
    assert "$effectivePathParts" in content
    assert "$managedPathSet" in content
    assert "Invoke-BridgeVersionProbe -ExecutablePath $candidatePath" in content
    assert "stale tg launcher remains ahead of managed shim" in content


def test_install_ps1_should_remove_unmanaged_tg_launchers_even_when_version_matches():
    content = _read_script("scripts/install.ps1")

    assert "Removed unmanaged tg launcher from PATH" in content
    assert "if ($candidateVersion -eq $managedVersionLine)" not in content


def test_install_ps1_should_uninstall_python_package_that_owns_stale_launcher():
    content = _read_script("scripts/install.ps1")

    assert "Attempting to uninstall stale tensor-grep package that owns PATH launcher" in content
    assert "-m pip uninstall -y tensor-grep" in content
    assert "Removed stale tensor-grep Python package from PATH owner" in content
    assert "$candidateOwnedByPackage" in content


def test_install_ps1_should_try_python_package_cleanup_when_version_probe_fails():
    content = _read_script("scripts/install.ps1")

    assert "$versionProbeFailed = $false" in content
    assert "$versionProbeFailed = $true" in content
    assert "if ($versionProbeFailed -or !$candidateVersion)" in content
    assert "-m pip show -f tensor-grep" in content
    assert "Remove-StalePythonPackageLauncher `" in content
    assert "<unreadable --version>" in content


def test_install_ps1_should_verify_python_package_ownership_before_removing_readable_launcher():
    content = _read_script("scripts/install.ps1")
    stale_path_function = content[content.index("function Remove-StalePathLauncher") :]
    cleanup_call = (
        "if (Remove-StalePythonPackageLauncher `\n"
        "                    -candidatePath $candidatePath `\n"
        "                    -candidateVersion $candidateVersion)"
    )

    assert cleanup_call in stale_path_function
    assert stale_path_function.index(cleanup_call) < stale_path_function.index(
        "Remove-Item -LiteralPath $candidatePath -Force -ErrorAction Stop"
    )
    assert "package ownership could not be verified" in stale_path_function


def test_install_ps1_should_skip_inaccessible_path_entries_when_scanning_launchers():
    content = _read_script("scripts/install.ps1")

    assert "Test-Path -LiteralPath $pathPart -ErrorAction Stop" in content
    assert "Test-Path -LiteralPath $candidatePath -ErrorAction Stop" in content
    assert "Resolve-Path -LiteralPath $candidatePath -ErrorAction Stop" in content
    assert "Skipping inaccessible PATH entry while checking tg launchers" in content


def test_install_ps1_should_remove_stale_same_dir_tg_launchers_before_cmd_shim():
    content = _read_script("scripts/install.ps1")
    shim_loop = content[content.index("$installedShimPaths = @()") :]

    assert '"tg.com", "tg.exe", "tg.bat", "tg.ps1"' in content
    assert 'if ($staleShimName -eq "tg.exe") {' in content
    assert "Test-TensorGrepLauncher -CandidatePath $staleShimPath" in content
    assert "Skipping foreign tg.exe in tensor-grep shim dir" in content
    assert (
        "Python subprocess tg.exe bridge was not installed because a foreign tg.exe already exists"
        in content
    )
    assert "function Remove-StaleShimLauncherWithRetry" in content
    assert "Start-Sleep -Milliseconds 250" in content
    assert "Unable to remove stale tg launcher shadowing managed shim after retry" in content
    assert "Remove-StaleShimLauncherWithRetry -Path $staleShimPath" in shim_loop
    assert "Remove-Item -LiteralPath $staleShimPath -Force" not in shim_loop
    assert "Removed stale tg launcher shadowing managed shim" in content
    assert content.index("Remove-StaleShimLauncherWithRetry -Path $staleShimPath") < content.index(
        "Write-AsciiFile -Path $cmdShimPath"
    )


def test_install_ps1_should_write_exe_bridge_for_python_subprocess_in_shim_dirs():
    content = _read_script("scripts/install.ps1")

    assert '$exeShimPath = "$shimDir\\tg.exe"' in content
    assert '$exeShimMarkerPath = "$shimDir\\tg.exe.tensor-grep-bridge"' in content
    assert (
        "Copy-Item -LiteralPath $nativeFrontdoorPath -Destination $exeShimStagingPath -Force -ErrorAction Stop"
        in content
    )
    assert (
        "Move-Item -LiteralPath $exeShimStagingPath -Destination $exeShimPath -Force -ErrorAction Stop"
        in content
    )
    assert (
        'Write-AsciiFile -Path $exeShimMarkerPath -Value "tensor-grep managed tg.exe bridge`r`n"'
        in content
    )
    assert "$installedShimPaths += $exeShimPath" in content
    assert "Python subprocess tg.exe bridge" in content
    assert "Python subprocess tg.exe bridge could not be refreshed" in content


def test_install_ps1_should_create_argv_safe_utf8_powershell_shims():
    content = _read_script("scripts/install.ps1")

    assert "$frontdoorPs1Path" in content
    assert "Write-Utf8NoBomFile -Path $ps1ShimPath -Value $ps1ShimContent" in content
    assert "`$tgInstallDir = Split-Path -Parent `$PSScriptRoot" in content
    assert '`$tgPythonExe = Join-Path `$tgInstallDir ".venv\\Scripts\\python.exe"' in content
    assert '$env:PYTHONUTF8 = "1"' in content
    assert '$env:PYTHONIOENCODING = "utf-8"' in content
    assert "$env:TG_SIDECAR_PYTHON = `$tgPythonExe" in content
    assert "if (Test-Path -LiteralPath `$tgNativeExe) {" in content
    assert "& `$tgNativeExe @args" in content
    assert "& `$tgPythonExe -I -X utf8 -m tensor_grep @args" in content
    assert '& (Join-Path `$PSScriptRoot "$shimRelToInstall\\bin\\tg.ps1") @args' in content
    assert 'function tg { & `"$frontdoorPs1Path`" @args }' in content
    assert 'Set-Alias -Name tg -Value `"$frontdoorCmdPath`"' not in content


def test_install_ps1_should_create_cmd_shims_without_child_command_percent_star_expansion():
    content = _read_script("scripts/install.ps1")

    assert "$cmdArgvBridgeContent" in content
    assert "TG_CMD_SHIM_ARGC" in content
    assert "TG_CMD_SHIM_ARG_%TG_CMD_SHIM_ARGC%=%~1" in content
    assert "subprocess.run([native_tg] + argv, check=False)" in content
    assert "raise SystemExit(completed.returncode)" in content
    assert "os.execv" not in content
    assert 'runpy.run_module("tensor_grep", run_name="__main__")' in content
    assert "%*" not in content
    assert " -m tensor_grep %*" not in content
    assert '`"$frontdoorCmdPath`" %*' not in content


def test_install_ps1_should_create_git_bash_shims_without_pathext():
    content = _read_script("scripts/install.ps1")

    assert "$frontdoorBashPath" in content
    assert "$msysInstallDir" in content
    assert 'if [ -f "$msysInstallDir/.venv/Scripts/python.exe" ]; then' in content
    assert 'TG_NATIVE="$msysInstallDir/bin/tg.exe"' in content
    assert 'TG_PYTHON="$msysInstallDir/.venv/Scripts/python.exe"' in content
    assert 'export TG_SIDECAR_PYTHON="`$TG_PYTHON"' in content
    assert 'export TG_NATIVE_TG_BINARY="`$TG_NATIVE"' in content
    assert 'if [ -f "`$TG_NATIVE" ]; then' in content
    assert '    exec "`$TG_NATIVE" "`$@"' in content
    assert 'exec "`$TG_PYTHON" -I -X utf8 -m tensor_grep "`$@"' in content


def test_install_ps1_should_create_wsl_aware_bash_shims():
    content = _read_script("scripts/install.ps1")

    assert "function Convert-ToWslPath" in content
    assert "$wslInstallDir = Convert-ToWslPath $installDir" in content
    assert 'TG_NATIVE="$wslInstallDir/bin/tg.exe"' in content
    assert 'TG_PYTHON="$wslInstallDir/.venv/Scripts/python.exe"' in content
    # The MSYS-native-path existence check (git-bash/MSYS: "/c/..." resolves) is tried FIRST;
    # only a miss falls through to the WSL-style "/mnt/c/..." paths in the else branch, since on
    # real WSL "/c/..." does not exist so the builtin `[ -f ]` test correctly fails closed to WSL.
    msys_check_index = content.index('if [ -f "$msysInstallDir/.venv/Scripts/python.exe" ]; then')
    wsl_branch_index = content.index('TG_NATIVE="$wslInstallDir/bin/tg.exe"')
    assert msys_check_index < wsl_branch_index


def test_install_ps1_bash_shim_is_single_hop_with_no_grep_wsl_probe():
    """Audit #94 Part B: the compat-shim bash files (~/bin/tg, ~/.local/bin/tg) must embed the
    front door's own MSYS-vs-WSL detection + native-or-python exec logic directly instead of
    exec-chaining to a second script, and that detection must be a builtin `[ -f ... ]` test, never
    a `grep` subprocess fork. Both were a per-invocation process-spawn tax paid on every bash `tg`
    call from git-bash/MSYS (~90-110ms for the extra hop, ~64-66ms/hop for the grep fork)."""
    content = _read_script("scripts/install.ps1")

    # No grep-based /proc/version probe anywhere in the generated shim/front-door content.
    assert "grep -qi microsoft" not in content
    assert "/proc/version" not in content

    # No exec-chain from the compat shim to a separately-templated front-door script. The old
    # 2-hop shape used a dedicated TG_FRONTDOOR variable + a second $bashShimContent template to
    # `exec` from the shim into $frontdoorBashPath; both are gone.
    assert "TG_FRONTDOOR" not in content
    assert "$bashShimContent" not in content
    assert "$wslFrontdoorPath" not in content
    assert "$msysFrontdoorPath" not in content

    # The compat-shim write reuses the SAME content variable as the staged front-door write, so
    # both files carry identical single-hop logic by construction (a shared source, not a
    # duplicated template that could drift out of sync).
    assert "Write-BashFile -Path $stagingFrontdoorBashPath -Value $frontdoorBashContent" in content
    assert "Write-BashFile -Path $bashShimPath -Value $frontdoorBashContent" in content


def test_install_ps1_should_write_bash_shims_without_windows_newline_append():
    content = _read_script("scripts/install.ps1")

    assert "function Write-AsciiFile" in content
    assert "function Write-BashFile" in content
    assert "[System.IO.File]::WriteAllText" in content
    assert "WSL bash treats CR in shebangs" in content
    assert '$lfValue = ($Value -replace "`r`n", "`n") -replace "`r", "`n"' in content
    assert "Set-Content -Path $frontdoorBashPath" not in content
    assert "Set-Content -Path $bashShimPath" not in content
    assert "Write-BashFile -Path $stagingFrontdoorBashPath -Value $frontdoorBashContent" in content
    assert "Write-BashFile -Path $bashShimPath -Value $frontdoorBashContent" in content


def test_install_sh_bash_shim_is_single_hop_copy_of_frontdoor():
    """Audit #94 Part B (symmetry check): install.sh's compat shims ($HOME/.local/bin/tg,
    $HOME/bin/tg) never had install.ps1's grep-based WSL probe (Linux/macOS have one canonical
    path convention, so there is no MSYS-vs-WSL branch to replace), but they DID re-exec the
    already-committed front door as a second bash process. The shim must instead be a
    byte-identical copy of the committed front door: 1 bash hop per invocation, not 2."""
    content = _read_script("scripts/install.sh")

    assert 'cp "$INSTALL_DIR/bin/tg" "$SHIM_PATH"' in content
    # The old wrapper-shim heredoc (a second bash process re-invoking the committed front door)
    # must be gone.
    assert '"$INSTALL_DIR/bin/tg" "\\$@"' not in content


def test_install_ps1_should_place_extras_before_pinned_version_specifier():
    content = _read_script("scripts/install.ps1")

    assert '"tensor-grep[gpu-win,nlp,ast]==$requestedVersion"' in content
    assert '"tensor-grep[ast,nlp]==$requestedVersion"' in content
    assert '"$pkgSpec[gpu-win,nlp,ast]"' not in content
    assert '"$pkgSpec[ast,nlp]"' not in content


def test_install_sh_should_place_extras_before_pinned_version_specifier() -> None:
    content = _read_script("scripts/install.sh")

    assert "build_pkg_requirement()" in content
    assert 'printf \'tensor-grep[%s]==%s\\n\' "$extras" "$REQUESTED_VERSION"' in content
    assert '"$PKG_SPEC[gpu,nlp,ast]"' not in content
    assert '"$PKG_SPEC[gpu-win,nlp,ast]"' not in content
    assert '"$PKG_SPEC[ast,nlp]"' not in content


def _find_working_bash() -> str:
    candidates: list[str] = []
    if sys.platform == "win32":
        for git_bash in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if Path(git_bash).is_file():
                candidates.append(git_bash)
    which_bash = shutil.which("bash")
    if which_bash and which_bash not in candidates:
        candidates.append(which_bash)
    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-c", "true"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            continue
        if probe.returncode == 0:
            return candidate
    pytest.skip("working bash not available")


def test_install_sh_generated_requirements_parse_with_packaging() -> None:
    from packaging.requirements import Requirement

    bash = _find_working_bash()
    content = _read_script("scripts/install.sh")

    pinned_match = re.search(r'^PINNED_RELEASE_VERSION="([^"]+)"', content, re.MULTILINE)
    assert pinned_match is not None, "Could not find PINNED_RELEASE_VERSION in scripts/install.sh"
    pinned_version = pinned_match.group(1)

    build_pkg_fn = (
        _extract_sh_function(content, "build_pkg_requirement")
        if "build_pkg_requirement()" in content
        else ""
    )
    block_match = re.search(
        r'^(TAG_VERSION="\$\{REQUESTED_VERSION:-\$PINNED_RELEASE_VERSION\}".*?)'
        r"^# Ensure AST runtime grammars",
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert block_match is not None, "Could not extract requirement block from scripts/install.sh"
    req_block = block_match.group(1)

    hardware_cases = (
        ("nvidia", {"gpu", "nlp", "ast"}, "--index-url https://download.pytorch.org/whl/cu128"),
        ("amd", {"gpu-win", "nlp", "ast"}, "--index-url https://download.pytorch.org/whl/rocm7.2"),
        ("cpu", {"ast", "nlp"}, ""),
    )
    channel_cases = (
        ("stable-pinned", "stable", "2.1.12"),
        ("stable-unpinned", "stable", ""),
        ("tag", "tag", ""),
        ("tag-pinned", "tag", "2.1.12"),
    )

    for hardware_flag, expected_extras, index_url in hardware_cases:
        for channel_label, install_channel, requested_version in channel_cases:
            bash_script = f"""
set -euo pipefail
PINNED_RELEASE_VERSION="{pinned_version}"
INSTALL_CHANNEL="{install_channel}"
REQUESTED_VERSION="{requested_version}"
HARDWARE_FLAG="{hardware_flag}"
INDEX_URL="{index_url}"
UV_BIN_PATH="uv_stub"
uv_stub() {{
    if [ "$1" = "pip" ] && [ "$2" = "install" ] && [ "$3" != "torch" ]; then
        printf 'REQ:%s\\n' "$3"
    fi
}}
{build_pkg_fn}
{req_block}
"""
            proc = subprocess.run(
                [bash, "-s"],
                input=bash_script.replace("\r\n", "\n").encode("utf-8"),
                capture_output=True,
                timeout=15,
            )
            stdout = proc.stdout.decode("utf-8", errors="replace")
            stderr = proc.stderr.decode("utf-8", errors="replace")
            assert proc.returncode == 0, (
                f"bash failed for {hardware_flag}/{channel_label} (rc={proc.returncode}):\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            )
            req_lines = [line[4:] for line in stdout.splitlines() if line.startswith("REQ:")]
            assert len(req_lines) == 1, (
                f"Expected 1 requirement for {hardware_flag}/{channel_label}, got {req_lines}"
            )
            req_str = req_lines[0]
            parsed = Requirement(req_str)
            assert parsed.name == "tensor-grep"
            assert parsed.extras == expected_extras
            if install_channel == "tag":
                expected_tag = requested_version or pinned_version
                assert (
                    parsed.url
                    == f"git+https://github.com/oimiragieo/tensor-grep.git@v{expected_tag}"
                )
                assert str(parsed.specifier) == ""
            elif requested_version:
                assert str(parsed.specifier) == f"=={requested_version}"
                assert parsed.url is None
            else:
                assert str(parsed.specifier) == ""
                assert parsed.url is None


def test_install_ps1_should_use_current_gpu_wheel_indexes():
    content = _read_script("scripts/install.ps1")

    assert "https://download.pytorch.org/whl/cu128" in content
    assert "Windows ROCm support is selected/experimental; configuring CPU fallback" in content
    assert "https://download.pytorch.org/whl/cu124" not in content
    assert "https://download.pytorch.org/whl/rocm6.0" not in content
    assert "https://download.pytorch.org/whl/rocm7.2" not in content


def test_install_ps1_should_refresh_tensor_grep_uv_cache_before_stable_install():
    content = _read_script("scripts/install.ps1")

    assert "Clearing cached tensor-grep package metadata" in content
    assert "& $uvPath cache clean tensor-grep" in content
    assert content.index("& $uvPath cache clean tensor-grep") < content.index(
        "& $uvPath pip install $pkgRequirement"
    )


def test_install_ps1_should_stage_install_before_replacing_existing_managed_dir():
    content = _read_script("scripts/install.ps1")

    assert '$stagingInstallDir = "$installDir.installing"' in content
    assert '$backupInstallDir = "$installDir.previous"' in content
    assert "Set-Location $stagingInstallDir" in content
    assert "Set-Location -Path $env:USERPROFILE" in content
    assert '$managedSubdirs = @(".venv", "bin")' in content
    assert "Move-Item -LiteralPath $currentSub -Destination $backupSub" in content
    assert "Move-Item -LiteralPath $stagedSub -Destination $targetSub" in content
    assert "Move-Item -LiteralPath $installDir -Destination $backupInstallDir" not in content
    assert "Move-Item -LiteralPath $stagingInstallDir -Destination $installDir" not in content
    assert "Restore-PreviousManagedInstall" in content
    assert "Write-AsciiFile -Path $stagingFrontdoorCmdPath" in content
    staged_frontdoor_write_index = content.index("Write-AsciiFile -Path $stagingFrontdoorCmdPath")
    assert staged_frontdoor_write_index < content.index(
        "Commit-StagedManagedInstall `", staged_frontdoor_write_index
    )
    assert "Remove-Item -Recurse -Force $installDir" not in content
    assert "Remove-Item -LiteralPath $installDir" not in content


def test_install_sh_should_target_native_frontdoor_instead_of_venv_console_script():
    content = _read_script("scripts/install.sh")

    assert any(
        marker in content
        for marker in (
            'mkdir -p "$INSTALL_DIR/bin"',
            'mkdir -p "$STAGING_INSTALL_DIR/bin"',
            'cat > "$INSTALL_DIR/bin/tg" << EOF',
            'cat > "$STAGING_INSTALL_DIR/bin/tg" << EOF',
            'TG_BIN_PATH="$INSTALL_DIR/bin/tg"',
        )
    )
    assert 'f"alias tg={shlex.quote(tg_bin_quoted)}"' in content
    assert '"$INSTALL_DIR/.venv/bin/tg"' not in content


def test_install_sh_should_download_release_native_frontdoor_and_configure_sidecar():
    content = _read_script("scripts/install.sh")

    assert "tg-linux-amd64-cpu" in content
    assert "tg-macos-amd64-cpu" in content
    assert 'NATIVE_BINARY="$INSTALL_DIR/bin/tg-native"' in content
    assert (
        "https://github.com/oimiragieo/tensor-grep/releases/download/v${INSTALLED_VERSION}"
        in content
    )
    assert 'export TG_SIDECAR_PYTHON="$INSTALL_DIR/.venv/bin/python"' in content
    assert 'export TG_NATIVE_TG_BINARY="\\$NATIVE_BINARY"' in content
    assert 'exec "\\$NATIVE_BINARY" "\\$@"' in content


def test_install_sh_should_require_opt_in_nvidia_native_frontdoor_with_cpu_fallback():
    content = _read_script("scripts/install.sh")

    assert "TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR" in content
    assert "TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR" in content
    assert "TG_NATIVE_FRONTDOOR_FLAVOR" in content
    assert "tg-linux-amd64-nvidia" in content
    assert (
        'TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="${TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR:-${TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR:-cpu}}"'
        in content
    )
    assert "auto:nvidia" not in content
    assert "Falling back to CPU native tg front-door asset" in content
    assert "asset flavor" in content
    assert "GPU promotion" not in content


def test_install_sh_should_write_native_frontdoor_metadata():
    content = _read_script("scripts/install.sh")

    assert 'STAGING_NATIVE_METADATA="$STAGING_INSTALL_DIR/bin/tg-native-metadata.json"' in content
    assert "tensor_grep_native_frontdoor_metadata" in content
    assert '"asset_flavor":' in content
    assert '"requested_asset_flavor":' in content
    assert '"asset_name":' in content
    assert "TG_NATIVE_FRONTDOOR_ASSET_NAME" in content
    assert content.index('cat > "$STAGING_NATIVE_METADATA"') < content.index(
        'cat > "$STAGING_INSTALL_DIR/bin/tg"'
    )


def test_install_sh_should_use_current_gpu_wheel_indexes():
    content = _read_script("scripts/install.sh")

    assert "https://download.pytorch.org/whl/cu128" in content
    assert "https://download.pytorch.org/whl/rocm7.2" in content
    assert "https://download.pytorch.org/whl/cu124" not in content
    assert "https://download.pytorch.org/whl/rocm6.0" not in content


def test_install_sh_should_write_frontdoor_inside_staging_before_swap():
    content = _read_script("scripts/install.sh")

    assert 'mkdir -p "$STAGING_INSTALL_DIR/bin"' in content
    assert 'STAGING_NATIVE_BINARY="$STAGING_INSTALL_DIR/bin/tg-native"' in content
    assert (
        'curl --proto \'=https\' --tlsv1.2 -fsSL "$NATIVE_URL" -o "$STAGING_NATIVE_BINARY.tmp"'
        in content
    )
    assert 'cat > "$STAGING_INSTALL_DIR/bin/tg" << EOF' in content
    assert 'chmod +x "$STAGING_INSTALL_DIR/bin/tg"' in content
    assert content.index('chmod +x "$STAGING_INSTALL_DIR/bin/tg"') < content.rindex(
        "\ncommit_staged_install"
    )


def test_install_sh_should_refresh_tensor_grep_uv_cache_before_stable_install():
    content = _read_script("scripts/install.sh")

    assert "Clearing cached tensor-grep package metadata" in content
    assert '"$UV_BIN_PATH" cache clean tensor-grep' in content
    assert content.index('"$UV_BIN_PATH" cache clean tensor-grep') < content.index(
        '"$UV_BIN_PATH" pip install "$PKG_REQUIREMENT"'
    )


def test_install_sh_pins_uv_version():
    # Supply-chain: download the pinned uv release archive directly from GitHub and verify its
    # SHA-256 against committed, inlined checksums before use. We do NOT pipe the remote astral.sh
    # installer script to a shell (that executes an unverified remote script); this brings Linux/
    # macOS to install.ps1 parity (see https://github.com/astral-sh/uv/issues/13074).
    content = _read_script("scripts/install.sh")
    assert "astral.sh/uv/install.sh" not in content
    assert "astral.sh/uv/${UV_VERSION}/install.sh" not in content
    assert 'UV_VERSION="0.13.4"' in content
    assert "github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-" in content
    for triple in (
        "x86_64-unknown-linux-gnu",
        "aarch64-unknown-linux-gnu",
        "x86_64-apple-darwin",
        "aarch64-apple-darwin",
    ):
        assert triple in content
    assert "sha256sum" in content or "shasum" in content
    assert "MISMATCH" in content

    # The inlined checksums must match the committed source of truth (scripts/uv_checksums.json) so
    # the two cannot drift. Unix triples contain '-'; the arch-only keys are for install.ps1.
    checksums = json.loads(Path("scripts/uv_checksums.json").read_text(encoding="utf-8"))
    for key, sha in checksums.items():
        if "-" in key.split("/", 1)[1]:
            assert sha in content, f"install.sh missing inlined uv checksum for {key}"


def test_install_ps1_pins_uv_version():
    # Supply-chain: download the pinned uv release zip directly from GitHub and verify its SHA-256
    # against a committed checksum table (scripts/uv_checksums.json) before use.  We do NOT run
    # the remote astral.sh installer script, which lacks binary checksum verification on Windows
    # (see https://github.com/astral-sh/uv/issues/13074).
    content = _read_script("scripts/install.ps1")
    assert "astral.sh/uv/install.ps1" not in content
    assert "astral.sh/uv/$uvVersion/install.ps1" not in content
    assert '$uvVersion = "0.13.4"' in content
    assert "github.com/astral-sh/uv/releases/download/$uvVersion" in content
    # The artifact name is arch-templated (uv-$uvArch-pc-windows-msvc) with both Windows arches.
    assert "uv-$uvArch-pc-windows-msvc" in content
    assert '"aarch64"' in content and '"x86_64"' in content
    assert "OSArchitecture" in content
    assert "Get-FileHash" in content
    assert "MISMATCH" in content
    assert "uv_checksums.json" in content or "$uvKnownSha256" in content


def test_install_sh_should_stage_install_before_replacing_existing_managed_dir():
    content = _read_script("scripts/install.sh")

    assert 'STAGING_INSTALL_DIR="$INSTALL_DIR.installing"' in content
    assert 'BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"' in content
    assert 'cd "$STAGING_INSTALL_DIR"' in content
    assert 'cd "$HOME"' in content
    assert 'MANAGED_SUBDIRS=(".venv" "bin")' in content
    assert 'mv "$INSTALL_DIR/$sub" "./$sub"' in content
    assert 'mv "$STAGING_INSTALL_DIR/$sub" "$INSTALL_DIR/$sub"' in content
    assert 'mv "$INSTALL_DIR" "$BACKUP_INSTALL_DIR"' not in content
    assert 'mv "$STAGING_INSTALL_DIR" "$INSTALL_DIR"' not in content
    assert "restore_previous_install" in content
    assert 'cat > "$STAGING_INSTALL_DIR/bin/tg"' in content
    staged_frontdoor_write_index = content.index('cat > "$STAGING_INSTALL_DIR/bin/tg"')
    assert staged_frontdoor_write_index < content.index(
        "commit_staged_install", staged_frontdoor_write_index
    )
    assert 'rm -rf "$INSTALL_DIR"\nmkdir -p "$INSTALL_DIR"' not in content
    assert 'rm -rf "$INSTALL_DIR"' not in content


def test_install_sh_should_refresh_managed_lsp_providers_via_frontdoor():
    content = _read_script("scripts/install.sh")

    assert "Installing managed external LSP providers" in content
    assert (
        'LSP_SETUP_JSON="$("$INSTALL_DIR/bin/tg" lsp-setup --json 2>/dev/null)" || LSP_SETUP_RC=$?'
        in content
    )
    assert '"$INSTALL_DIR/.venv/bin/python" -c' in content
    assert "Managed external LSPs ready: {avail}/{total}" in content
    assert "Managed external LSP providers installed." in content
    assert "Managed external LSP provider setup failed; run 'tg lsp-setup' manually." in content


# ---------------------------------------------------------------------------
# uv_checksums.json integrity tests (installer-uv-sha slice)
# ---------------------------------------------------------------------------


def test_uv_checksums_json_has_both_arch_shas_with_64_hex_digits():
    """Both committed SHAs must be present and be valid 64-character lowercase hex strings.

    These are the SHA-256 digests of uv-<triple>-pc-windows-msvc.zip for uv 0.13.4,
    fetched from the official GitHub release sidecar files (.zip.sha256).  They are
    used by install.ps1 to verify the downloaded zip BEFORE extracting or running uv.
    """
    checksums_path = ROOT / "scripts" / "uv_checksums.json"
    assert checksums_path.exists(), "scripts/uv_checksums.json is missing"
    data = json.loads(checksums_path.read_text(encoding="utf-8"))

    for arch in ("x86_64", "aarch64"):
        key = f"0.13.4/{arch}"
        assert key in data, f"Missing key '{key}' in uv_checksums.json"
        sha = data[key]
        assert isinstance(sha, str), f"SHA for '{key}' must be a string, got {type(sha)}"
        assert len(sha) == 64, (
            f"SHA for '{key}' must be 64 hex chars (SHA-256), got {len(sha)}: {sha!r}"
        )
        assert re.fullmatch(r"[0-9a-f]{64}", sha), (
            f"SHA for '{key}' must be lowercase hex, got: {sha!r}"
        )


def test_install_ps1_uv_embedded_shas_match_checksums_json():
    """The SHAs embedded in install.ps1 must match scripts/uv_checksums.json exactly.

    Both must be updated together when bumping uv; this test catches drift.
    """
    checksums_path = ROOT / "scripts" / "uv_checksums.json"
    data = json.loads(checksums_path.read_text(encoding="utf-8"))
    content = _read_script("scripts/install.ps1")

    for arch in ("x86_64", "aarch64"):
        sha = data[f"0.13.4/{arch}"]
        assert sha in content, (
            f"SHA for uv 0.13.4/{arch} ({sha}) is in uv_checksums.json but not embedded in "
            f"install.ps1. Update the $uvKnownSha256 table in install.ps1."
        )


def test_ValidateUvChecksums_AllSupportedPlatforms_HasExactSixFixedVersionEntries() -> None:
    checksums_path = ROOT / "scripts" / "uv_checksums.json"

    data = json.loads(checksums_path.read_text(encoding="utf-8"))

    assert data == {
        "0.13.4/x86_64": "ccec7508a07d9933d7cb1261880633efcf1f30d6e6eddab21823f1dae6f23225",
        "0.13.4/aarch64": "c4bc5a9534b2bb6a12fe29ea748445e1a6f9cb7bb275211c4fb74c52ecf317a5",
        "0.13.4/x86_64-unknown-linux-gnu": "2b428396f12572d4429cf210ca234dd599a33b3af0958a4d5ed569d63e3f344f",
        "0.13.4/aarch64-unknown-linux-gnu": "1ae72b4718729e2ccc4f1ae2c6d1e531ca8467800e0546e9130b3886023a60ab",
        "0.13.4/x86_64-apple-darwin": "7be2dcd316122f4b3e5a0a7889f6248266c14425374e105ff7dc9779184603a6",
        "0.13.4/aarch64-apple-darwin": "e0b1d4743ce64c55d9f0f4a444afa6b81125680070ee04e853fcd0f6c1ebf8f1",
    }


def test_install_ps1_downloads_uv_binary_directly_and_verifies_checksum():
    """install.ps1 must download uv as a zip from GitHub and verify SHA-256 before use.

    It must NOT run the remote astral.sh installer script, which lacks binary checksum
    verification on Windows (https://github.com/astral-sh/uv/issues/13074).
    """
    content = _read_script("scripts/install.ps1")

    # Must NOT run the remote astral.sh PowerShell installer.
    assert "astral.sh/uv/$uvVersion/install.ps1" not in content
    assert "uv_install.ps1" not in content

    # Must detect OS architecture for multi-arch support.
    assert "[System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture" in content
    assert '"aarch64"' in content
    assert '"x86_64"' in content

    # Must download the release zip from GitHub and verify SHA-256 before use.
    assert "github.com/astral-sh/uv/releases/download/$uvVersion" in content
    assert "pc-windows-msvc.zip" in content
    assert "Get-FileHash" in content
    assert "SHA256" in content
    assert "Expand-Archive" in content

    # Must fail closed: abort if checksum does not match.
    assert "MISMATCH" in content
    assert "Aborting" in content

    # Must clean up the temporary zip even on failure (inner try/finally).
    assert "Remove-Item -LiteralPath $uvZipPath" in content

    # Must clean up the isolated download and extract directory in the outer finally block.
    assert "$uvTempDir" in content
    finally_block = content[content.rindex("finally {") :]
    assert "$uvTempDir" in finally_block


def test_install_sh_notes_self_verification_of_uv_archive():
    """install.sh must explain that it verifies its pinned uv archive itself."""
    content = _read_script("scripts/install.sh")
    assert "self-verif" in content
    assert "uv_checksums.json" in content


def test_install_ps1_ignores_fake_path_uv_even_when_it_reports_the_pin():
    content = _read_script("scripts/install.ps1")
    uv_setup = content[
        content.index('$uvVersion = "') : content.index("# 2. Detect GPU Configuration")
    ]

    # A fake PATH uv printing the pin is never queried or selected.
    assert 'Get-Command "uv"' not in uv_setup
    assert "--version" not in uv_setup
    assert '$uvPath = "uv"' not in uv_setup
    assert "$uvPath = $uvExePath" in uv_setup
    assert uv_setup.index("Get-FileHash") < uv_setup.index("Expand-Archive")
    assert uv_setup.index("Expand-Archive") < uv_setup.index("$uvPath = $uvExePath")
    assert "$uvTempPath = Join-Path $env:TEMP" in uv_setup
    assert "[guid]::NewGuid()" in uv_setup
    assert "New-Item -ItemType Directory -Path $uvTempPath -ErrorAction Stop" in uv_setup
    assert "$uvTempDir = $uvTempPath" in uv_setup
    assert "$uvZipPath = Join-Path $uvTempDir" in uv_setup
    assert "& $uvPath venv" in content


def test_install_sh_ignores_fake_path_uv_even_when_it_reports_the_pin():
    content = _read_script("scripts/install.sh")
    uv_setup = content[
        content.index('UV_VERSION="') : content.index("# 2. Detect GPU Configuration")
    ]

    # A fake PATH uv printing the pin is never queried or selected.
    assert content.index('UV_TMP_DIR=""') < content.index("trap restore_original_dir EXIT")
    assert "command -v uv" not in uv_setup
    assert "uv --version" not in uv_setup
    assert "uv_trusted" not in uv_setup
    checksum_check = uv_setup.index('if [ "${uv_actual_sha}" != "${uv_expected_sha}" ]')
    extract_archive = uv_setup.index('tar -xzf "${uv_tmp}/uv.tar.gz"')
    select_archive_binary = uv_setup.index('UV_BIN_PATH="$(find')
    assert checksum_check < extract_archive < select_archive_binary
    assert '"$UV_BIN_PATH" venv' in content
    assert '"$UV_BIN_PATH" pip install' in content


def test_install_sh_does_not_persist_bootstrap_uv_to_user_bin():
    content = _read_script("scripts/install.sh")
    uv_setup = content[
        content.index('UV_VERSION="') : content.index("# 2. Detect GPU Configuration")
    ]

    assert 'cp "$UV_BIN_PATH" "$HOME/.local/bin/uv"' not in uv_setup
    assert "name uvx" not in uv_setup
    assert 'export PATH="$HOME/.local/bin:$PATH"' not in uv_setup


def test_install_ps1_has_no_utf8_bom_for_iex_compatibility():
    raw_bytes = (ROOT / "scripts" / "install.ps1").read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert raw_bytes.startswith(b"<#")


def test_install_ps1_verifies_bridge_version_with_retry_and_recognizes_v2_native_tg():
    content = _read_script("scripts/install.ps1")

    launcher_fn = content[
        content.index("function Test-TensorGrepLauncher") : content.index(
            "function Remove-StaleShimLauncherWithRetry"
        )
    ]
    assert 'Test-Path -LiteralPath "$CandidatePath.tensor-grep-bridge"' not in launcher_fn
    assert "Search code, follow symbols" in launcher_fn
    assert "blast-radius" in launcher_fn
    assert "diff-impact" in launcher_fn

    probe_fn = content[
        content.index("function Invoke-BridgeVersionProbe") : content.index(
            "function Remove-StaleShimLauncherWithRetry"
        )
    ]
    assert "WaitForExit($TimeoutMs)" in probe_fn
    assert "$proc.Kill()" in probe_fn
    assert "$proc.ExitCode" in probe_fn

    assert "$expectedBridgeVersion" in content
    assert "$exeShimStagingPath" in content
    assert "Move-Item -LiteralPath $exeShimStagingPath -Destination $exeShimPath -Force" in content
    assert "for ($bridgeAttempt = 1; $bridgeAttempt -le 3; $bridgeAttempt++)" in content
    assert (
        "Invoke-BridgeVersionProbe -ExecutablePath $exeShimStagingPath -TimeoutMs 5000" in content
    )
    assert (
        "($bridgeExitCode -eq 0) -and ($bridgeActualVersion -eq $expectedBridgeVersion)" in content
    )
    assert "Start-Sleep -Milliseconds 250" in content
    assert (
        "Remove-Item -LiteralPath $exeShimStagingPath -Force -ErrorAction SilentlyContinue"
        in content
    )
    assert content.index(
        "Invoke-BridgeVersionProbe -ExecutablePath $exeShimStagingPath -TimeoutMs 5000"
    ) < content.index("Move-Item -LiteralPath $exeShimStagingPath -Destination $exeShimPath -Force")
    assert "Python subprocess tg.exe bridge could not be refreshed or verified at" in content
    assert (
        "Copy-Item -LiteralPath '$nativeFrontdoorPath' -Destination '$exeShimPath' -Force"
        in content
    )


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_test_tensor_grep_launcher_rejects_foreign_even_with_fake_marker(
    tmp_path: Path,
):
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell not available")

    content = _read_script("scripts/install.ps1")
    launcher_fn = content[
        content.index("function Test-TensorGrepLauncher") : content.index(
            "function Remove-StaleShimLauncherWithRetry"
        )
    ]

    foreign_tg = tmp_path / "foreign-tg.cmd"
    foreign_tg.write_text("@echo off\r\necho Foreign tg tool help\r\n", encoding="ascii")
    (tmp_path / "foreign-tg.cmd.tensor-grep-bridge").write_text(
        "tensor-grep managed tg.exe bridge\r\n", encoding="ascii"
    )

    partial_tg = tmp_path / "partial-tg.cmd"
    partial_tg.write_text(
        "@echo off\r\necho Search code, follow symbols\r\necho blast-radius\r\n",
        encoding="ascii",
    )

    managed_tg = tmp_path / "managed-tg.cmd"
    managed_tg.write_text(
        "@echo off\r\n"
        "echo Search code, follow symbols\r\n"
        "echo blast-radius\r\n"
        "echo diff-impact\r\n",
        encoding="ascii",
    )

    harness = tmp_path / "harness.ps1"
    harness.write_text(
        launcher_fn
        + "\n"
        + f"$foreign = Test-TensorGrepLauncher -CandidatePath '{foreign_tg}' -VersionLine 'tg 2.1.5'\n"
        + f"$partial = Test-TensorGrepLauncher -CandidatePath '{partial_tg}' -VersionLine 'tg 2.1.5'\n"
        + f"$managed = Test-TensorGrepLauncher -CandidatePath '{managed_tg}' -VersionLine 'tg 2.1.5'\n"
        + 'Write-Output "$foreign,$partial,$managed"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert proc.stdout.strip() == "False,False,True"


def test_install_sh_has_lf_line_endings_and_renders_lsp_summary_via_stdin():
    raw_bytes = (ROOT / "scripts" / "install.sh").read_bytes()
    assert b"\r\n" not in raw_bytes
    content = raw_bytes.decode("utf-8")
    match = re.search(
        r'"\$INSTALL_DIR/\.venv/bin/python" -c \'\n(.*?)\n\' 2>/dev/null',
        content,
        re.DOTALL,
    )
    assert match is not None, "Expected python -c summary formatter in scripts/install.sh"
    snippet = match.group(1)

    sample_payload = json.dumps({
        "summary": {
            "available_count": 4,
            "total_count": 13,
            "available_languages": ["python", "javascript", "typescript", "php"],
            "next_step_hint": "Optional toolchain LSPs not installed (rust, go, csharp; tree-sitter fallback active).",
        }
    })
    proc = subprocess.run(
        [sys.executable, "-c", snippet],
        input=sample_payload,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert proc.stdout.splitlines() == [
        "      Managed external LSPs ready: 4/13 (python, javascript, typescript, php).",
        "      Optional toolchain LSPs not installed (rust, go, csharp; tree-sitter fallback active).",
    ]

    bad_proc = subprocess.run(
        [sys.executable, "-c", snippet],
        input="{not valid json",
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert bad_proc.stdout == ""


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_parses_cleanly_and_renders_lsp_summary(tmp_path: Path):
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell not available")

    install_ps1 = ROOT / "scripts" / "install.ps1"
    raw_bytes = install_ps1.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    parse_cmd = (
        "$tokens = $null; $errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{install_ps1}', [ref]$tokens, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    subprocess.run(
        [pwsh, "-NoProfile", "-Command", parse_cmd],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )

    fake_cmd = tmp_path / "fake-tg.cmd"
    payload = json.dumps({
        "summary": {
            "available_count": 4,
            "total_count": 13,
            "available_languages": ["python", "javascript", "typescript", "php"],
            "next_step_hint": "Optional toolchain LSPs not installed (rust, go, csharp; tree-sitter fallback active).",
        }
    })
    (tmp_path / "payload.json").write_text(payload, encoding="utf-8")
    fake_cmd.write_text(
        f'@echo off\r\ntype "{tmp_path / "payload.json"}"\r\n',
        encoding="ascii",
    )

    content = install_ps1.read_text(encoding="utf-8")
    block_start = content.index('Write-Host "      Installing managed external LSP providers..."')
    block_end = content.index("$shimDirs = @(", block_start)
    lsp_block = content[block_start:block_end].replace("Write-Host", "Write-Output")

    harness = tmp_path / "lsp_summary_harness.ps1"
    harness.write_text(
        f"$frontdoorCmdPath = '{fake_cmd}'\n" + lsp_block,
        encoding="utf-8",
    )
    proc = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert "      Managed external LSPs ready: 4/13 (python, javascript, typescript, php)." in lines
    assert (
        "      Optional toolchain LSPs not installed (rust, go, csharp; tree-sitter fallback active)."
        in lines
    )


def test_install_sh_enforces_https_tlsv12_on_all_curls_and_warns_when_cosign_missing() -> None:
    content = _read_script("scripts/install.sh")

    assert "curl -fL " not in content
    assert "curl -fLsS" not in content
    curl_lines = [
        line.strip()
        for line in content.splitlines()
        if re.search(r"\bcurl\b", line) and not line.strip().startswith("#")
    ]
    assert len(curl_lines) == 4
    for line in curl_lines:
        assert "curl --proto '=https' --tlsv1.2 -fsSL" in line

    verify_fn = content[
        content.index("_verify_cosign_bundle()") : content.index("_verify_native_asset()")
    ]
    assert "WARNING:" in verify_fn
    assert "--verify-cosign" in verify_fn
    assert ">&2" in verify_fn


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_enforces_tls12_https_urls_and_warns_when_cosign_missing(
    tmp_path: Path,
) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell not available")

    content = _read_script("scripts/install.ps1")
    assert "[Net.ServicePointManager]::SecurityProtocol -bor" not in content
    assert "[Net.SecurityProtocolType]::Tls12" in content
    assert '"Tls12, Tls13"' in content
    assert "function Assert-HttpsUrl" in content
    assert "function Invoke-HttpsDownload" in content
    assert "MaximumRedirection = 0" in content
    assert content.count("Invoke-WebRequest @invokeParams") == 1
    assert content.count("Invoke-HttpsDownload -Url") == 4

    helpers = content[
        content.index("function Assert-HttpsUrl") : content.index(
            "function Install-NativeFrontdoorBinary"
        )
    ]
    empty_path_dir = tmp_path / "empty-path"
    empty_path_dir.mkdir()
    harness = tmp_path / "https_and_cosign_harness.ps1"
    harness.write_text(
        helpers
        + "\n"
        + "$WarningPreference = 'Continue'\n"
        + "$env:Path = '"
        + str(empty_path_dir)
        + "'\n"
        + "Assert-HttpsUrl -Url 'https://github.com/oimiragieo/tensor-grep'\n"
        + "$rejectedHttp = $false\n"
        + "try { Assert-HttpsUrl -Url 'http://example.invalid/tg' } catch { $rejectedHttp = $true }\n"
        + "$script:visited = @()\n"
        + "function Invoke-WebRequest {\n"
        + "    param([string]$Uri, [string]$OutFile, [int]$MaximumRedirection, [string]$SslProtocol, [switch]$UseBasicParsing)\n"
        + "    $script:visited += $Uri\n"
        + "    if ($Uri -eq 'https://github.com/start') {\n"
        + "        return [pscustomobject]@{ StatusCode = 302; Headers = @{ Location = '/rel/ok' } }\n"
        + "    }\n"
        + "    if ($Uri -eq 'https://github.com/rel/ok') {\n"
        + "        Set-Content -Path $OutFile -Value 'ok'\n"
        + "        return [pscustomobject]@{ StatusCode = 200; Headers = @{} }\n"
        + "    }\n"
        + "    if ($Uri -eq 'https://github.com/downgrade') {\n"
        + "        return [pscustomobject]@{ StatusCode = 302; Headers = @{ Location = 'http://evil.invalid/payload' } }\n"
        + "    }\n"
        + "    if ($Uri -eq 'https://github.com/exception-redirect') {\n"
        + "        if ('Microsoft.PowerShell.Commands.HttpResponseException' -as [type]) {\n"
        + "            $respMsg = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::Found)\n"
        + "            $respMsg.Headers.Location = [System.Uri]::new('/rel/ok', [System.UriKind]::Relative)\n"
        + "            throw [Microsoft.PowerShell.Commands.HttpResponseException]::new('302 Found', $respMsg)\n"
        + "        }\n"
        + "        return [pscustomobject]@{ StatusCode = 302; Headers = @{ Location = '/rel/ok' } }\n"
        + "    }\n"
        + "    if ($Uri -like 'https://github.com/loop*') {\n"
        + "        return [pscustomobject]@{ StatusCode = 302; Headers = @{ Location = 'https://github.com/loop-next' } }\n"
        + "    }\n"
        + '    throw "Unexpected URL: $Uri"\n'
        + "}\n"
        + "$okOut = '"
        + str(tmp_path / "ok.bin")
        + "'\n"
        + "Invoke-HttpsDownload -Url 'https://github.com/start' -OutFile $okOut\n"
        + "Remove-Item -LiteralPath $okOut -Force -ErrorAction SilentlyContinue\n"
        + "Invoke-HttpsDownload -Url 'https://github.com/exception-redirect' -OutFile $okOut\n"
        + "$exceptionRedirectOk = (Test-Path -LiteralPath $okOut)\n"
        + "$downgradeRejected = $false\n"
        + "try { Invoke-HttpsDownload -Url 'https://github.com/downgrade' -OutFile $okOut } catch { $downgradeRejected = $_ -match 'Refusing non-HTTPS' }\n"
        + "$downgradeReachedHttp = ($script:visited -contains 'http://evil.invalid/payload')\n"
        + "$loopRejected = $false\n"
        + "try { Invoke-HttpsDownload -Url 'https://github.com/loop' -OutFile $okOut } catch { $loopRejected = $_ -match 'Too many HTTP redirects' }\n"
        + "$bundlePath = '"
        + str(tmp_path / "bundle.sigstore.json")
        + "'\n"
        + "$filePath = '"
        + str(tmp_path / "tg.exe")
        + "'\n"
        + "Set-Content -Path $filePath -Value 'stub'\n"
        + "Test-CosignSignature -FilePath $filePath -BundleUrl 'https://example.invalid/b.sigstore.json' -BundleTempPath $bundlePath -RequireCosign $false 3>&1 | ForEach-Object { Write-Output \"WARN:$_\" }\n"
        + "$strictFailed = $false\n"
        + "try { Test-CosignSignature -FilePath $filePath -BundleUrl 'https://example.invalid/b.sigstore.json' -BundleTempPath $bundlePath -RequireCosign $true } catch { $strictFailed = $true }\n"
        + 'Write-Output ("VISITED=" + ($script:visited -join ","))\n'
        + 'Write-Output "HTTP:$rejectedHttp,EX_REDIRECT:$exceptionRedirectOk,DOWNGRADE:$downgradeRejected,HTTP_CALLED:$downgradeReachedHttp,LOOP:$loopRejected,STRICT:$strictFailed"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert "WARN:'cosign' not found on PATH" in proc.stdout
    assert "-verifycosign" in proc.stdout.lower()
    assert "https://github.com/start,https://github.com/rel/ok" in proc.stdout
    assert "https://github.com/exception-redirect,https://github.com/rel/ok" in proc.stdout
    assert (
        "HTTP:True,EX_REDIRECT:True,DOWNGRADE:True,HTTP_CALLED:False,LOOP:True,STRICT:True"
        in proc.stdout
    )


def _extract_sh_function(content: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}\(\)\s*\{{.*?^\}}", content, re.MULTILINE | re.DOTALL)
    assert match is not None, f"Could not extract bash function {name} from scripts/install.sh"
    return match.group(0)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_commit_and_rollback_preserve_persistent_user_data(tmp_path: Path) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell not available")

    install_ps1 = ROOT / "scripts" / "install.ps1"

    fresh_root = tmp_path / "fresh"
    fresh_install = fresh_root / ".tensor-grep"
    fresh_staging = fresh_root / ".tensor-grep.installing"
    fresh_backup = fresh_root / ".tensor-grep.previous"
    (fresh_staging / ".venv").mkdir(parents=True)
    (fresh_staging / "bin").mkdir(parents=True)
    (fresh_staging / ".venv" / "new.txt").write_text("v1-venv", encoding="utf-8")
    (fresh_staging / "bin" / "new.txt").write_text("v1-bin", encoding="utf-8")

    upgrade_root = tmp_path / "upgrade"
    upgrade_install = upgrade_root / ".tensor-grep"
    upgrade_staging = upgrade_root / ".tensor-grep.installing"
    upgrade_backup = upgrade_root / ".tensor-grep.previous"
    for rel, text in (
        (".venv/old.txt", "v1-venv"),
        ("bin/old.txt", "v1-bin"),
        ("keys/evidence_ed25519.key", "PRIVATE-KEY-BYTES"),
        ("models/potion-code-16M/w.bin", "MODEL-WEIGHTS"),
        ("custom/note.txt", "USER-NOTE"),
    ):
        path = upgrade_install / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (upgrade_staging / ".venv").mkdir(parents=True)
    (upgrade_staging / "bin").mkdir(parents=True)
    (upgrade_staging / ".venv" / "new.txt").write_text("v2-venv", encoding="utf-8")
    (upgrade_staging / "bin" / "new.txt").write_text("v2-bin", encoding="utf-8")

    promo_root = tmp_path / "promo_fail"
    promo_install = promo_root / ".tensor-grep"
    promo_staging = promo_root / ".tensor-grep.installing"
    promo_backup = promo_root / ".tensor-grep.previous"
    for rel, text in (
        (".venv/old.txt", "v1-venv"),
        ("bin/old.txt", "v1-bin"),
        ("keys/evidence_ed25519.key", "PRIVATE-KEY-BYTES"),
        ("models/potion-code-16M/w.bin", "MODEL-WEIGHTS"),
        ("custom/note.txt", "USER-NOTE"),
    ):
        path = promo_install / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (promo_staging / ".venv").mkdir(parents=True)
    (promo_staging / "bin").mkdir(parents=True)
    (promo_staging / ".venv" / "new.txt").write_text("v2-venv", encoding="utf-8")
    (promo_staging / "bin" / "new.txt").write_text("v2-bin", encoding="utf-8")

    backup_root = tmp_path / "backup_fail"
    backup_install = backup_root / ".tensor-grep"
    backup_staging = backup_root / ".tensor-grep.installing"
    backup_backup = backup_root / ".tensor-grep.previous"
    for rel, text in (
        (".venv/old.txt", "v1-venv"),
        ("bin/old.txt", "v1-bin"),
        ("keys/evidence_ed25519.key", "PRIVATE-KEY-BYTES"),
        ("models/potion-code-16M/w.bin", "MODEL-WEIGHTS"),
        ("custom/note.txt", "USER-NOTE"),
    ):
        path = backup_install / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (backup_staging / ".venv").mkdir(parents=True)
    (backup_staging / "bin").mkdir(parents=True)
    (backup_staging / ".venv" / "new.txt").write_text("v2-venv", encoding="utf-8")
    (backup_staging / "bin" / "new.txt").write_text("v2-bin", encoding="utf-8")

    harness = tmp_path / "commit_rollback_harness.ps1"
    harness.write_text(
        f"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{install_ps1}', [ref]$tokens, [ref]$errors)
if ($errors -and $errors.Count -gt 0) {{
    throw ("Parse error in install.ps1: " + ($errors[0].Message))
}}
$fns = $ast.FindAll({{
    param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -in @('Restore-PreviousManagedInstall', 'Recover-IncompleteManagedActivation', 'Commit-StagedManagedInstall')
}}, $true)
if ($fns.Count -ne 3) {{
    throw "Expected Restore-PreviousManagedInstall, Recover-IncompleteManagedActivation, and Commit-StagedManagedInstall in install.ps1"
}}
foreach ($fn in $fns) {{
    . ([scriptblock]::Create($fn.Extent.Text))
}}

$script:failSourceExact = $null
$script:failSourceSuffix = $null
$script:failDestMatch = $null
function Move-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [string]$Destination,
        [switch]$Force
    )
    $src = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    if ($script:failDestMatch -and ($Destination -like $script:failDestMatch)) {{
        if (($script:failSourceExact -and ($src -eq $script:failSourceExact)) -or
            ($script:failSourceSuffix -and ($src -like $script:failSourceSuffix))) {{
            throw "Simulated move failure: $src -> $Destination"
        }}
    }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
}}

Commit-StagedManagedInstall -installDir '{fresh_install}' -stagingInstallDir '{fresh_staging}' -backupInstallDir '{fresh_backup}'
Commit-StagedManagedInstall -installDir '{upgrade_install}' -stagingInstallDir '{upgrade_staging}' -backupInstallDir '{upgrade_backup}'

$promoFailed = $false
$script:failSourceExact = '{promo_staging}'
$script:failSourceSuffix = '*{promo_staging.name}\\bin'
$script:failDestMatch = '*{promo_install.name}*'
try {{
    Commit-StagedManagedInstall -installDir '{promo_install}' -stagingInstallDir '{promo_staging}' -backupInstallDir '{promo_backup}'
}} catch {{
    $promoFailed = $true
}}

$backupFailed = $false
$script:failSourceExact = $null
$script:failSourceSuffix = '*\\bin'
$script:failDestMatch = '*{backup_backup.name}*'
try {{
    Commit-StagedManagedInstall -installDir '{backup_install}' -stagingInstallDir '{backup_staging}' -backupInstallDir '{backup_backup}'
}} catch {{
    $backupFailed = $true
}}

Write-Output "PROMO_FAILED:$promoFailed;BACKUP_FAILED:$backupFailed"
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    # Fresh install
    assert (fresh_install / ".venv" / "new.txt").read_text(encoding="utf-8") == "v1-venv"
    assert (fresh_install / "bin" / "new.txt").read_text(encoding="utf-8") == "v1-bin"
    assert not fresh_staging.exists()
    assert not fresh_backup.exists()

    # Upgrade preserves persistent user data while swapping .venv and bin
    assert (upgrade_install / "keys" / "evidence_ed25519.key").exists(), (
        "persistent key missing after upgrade"
    )
    assert (upgrade_install / "keys" / "evidence_ed25519.key").read_text(
        encoding="utf-8"
    ) == "PRIVATE-KEY-BYTES"
    assert (upgrade_install / "models" / "potion-code-16M" / "w.bin").read_text(
        encoding="utf-8"
    ) == "MODEL-WEIGHTS"
    assert (upgrade_install / "custom" / "note.txt").read_text(encoding="utf-8") == "USER-NOTE"
    assert (upgrade_install / ".venv" / "new.txt").read_text(encoding="utf-8") == "v2-venv"
    assert (upgrade_install / "bin" / "new.txt").read_text(encoding="utf-8") == "v2-bin"
    assert not (upgrade_install / ".venv" / "old.txt").exists()
    assert not (upgrade_install / "bin" / "old.txt").exists()
    assert not upgrade_staging.exists()
    assert not upgrade_backup.exists()

    # Failed-promotion rollback restores .venv and bin and preserves persistent user data
    assert "PROMO_FAILED:True" in proc.stdout
    assert (promo_install / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"
    assert (promo_install / "bin" / "old.txt").read_text(encoding="utf-8") == "v1-bin"
    assert not (promo_install / ".venv" / "new.txt").exists()
    assert not (promo_install / "bin" / "new.txt").exists()
    assert (promo_install / "keys" / "evidence_ed25519.key").read_text(
        encoding="utf-8"
    ) == "PRIVATE-KEY-BYTES"
    assert (promo_install / "models" / "potion-code-16M" / "w.bin").read_text(
        encoding="utf-8"
    ) == "MODEL-WEIGHTS"
    assert (promo_install / "custom" / "note.txt").read_text(encoding="utf-8") == "USER-NOTE"
    assert not promo_backup.exists()

    # Failed-backup rollback restores .venv and leaves bin and persistent user data intact
    assert "BACKUP_FAILED:True" in proc.stdout
    assert (backup_install / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"
    assert (backup_install / "bin" / "old.txt").read_text(encoding="utf-8") == "v1-bin"
    assert (backup_install / "keys" / "evidence_ed25519.key").read_text(
        encoding="utf-8"
    ) == "PRIVATE-KEY-BYTES"
    assert (backup_install / "models" / "potion-code-16M" / "w.bin").read_text(
        encoding="utf-8"
    ) == "MODEL-WEIGHTS"
    assert (backup_install / "custom" / "note.txt").read_text(encoding="utf-8") == "USER-NOTE"
    assert not backup_backup.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_interruption_recovery_and_fail_closed_backup_cleanup(
    tmp_path: Path,
) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell not available")

    install_ps1 = ROOT / "scripts" / "install.ps1"

    def seed(root: Path, files: dict[str, str]) -> None:
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    v1_files = {
        ".venv/old.txt": "v1-venv",
        "bin/old.txt": "v1-bin",
        "keys/evidence_ed25519.key": "PRIVATE-KEY-BYTES",
    }
    v2_files = {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"}

    cases = {}
    for name in ("break_backup", "break_promo", "prior_incomplete", "pre_rm_fail", "post_rm_fail"):
        base = tmp_path / name
        inst = base / ".tensor-grep"
        stg = base / ".tensor-grep.installing"
        bak = base / ".tensor-grep.previous"
        if name == "prior_incomplete":
            seed(
                inst,
                {"bin/old.txt": "v1-bin", "keys/evidence_ed25519.key": "PRIVATE-KEY-BYTES"},
            )
            seed(bak, {".venv/old.txt": "v1-venv", ".tg-activation-in-progress": "backup"})
        else:
            seed(inst, v1_files)
        if name == "pre_rm_fail":
            seed(bak, {"stale.txt": "keep-me"})
        seed(stg, v2_files)
        cases[name] = (inst, stg, bak)

    harness = tmp_path / "hardening_harness.ps1"
    harness.write_text(
        f"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{install_ps1}', [ref]$tokens, [ref]$errors)
if ($errors -and $errors.Count -gt 0) {{
    throw ("Parse error in install.ps1: " + ($errors[0].Message))
}}
$fns = $ast.FindAll({{
    param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -in @('Restore-PreviousManagedInstall', 'Recover-IncompleteManagedActivation', 'Commit-StagedManagedInstall')
}}, $true)
foreach ($fn in $fns) {{
    . ([scriptblock]::Create($fn.Extent.Text))
}}
$hasRecoverFn = ($fns | Where-Object {{ $_.Name -eq 'Recover-IncompleteManagedActivation' }}).Count -eq 1

$script:breakSourceSuffix = $null
$script:breakDestMatch = $null
$script:failSourceSuffix = $null
$script:failDestMatch = $null
function Move-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [string]$Destination,
        [switch]$Force
    )
    $src = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    if ($script:breakDestMatch -and ($Destination -like $script:breakDestMatch) -and ($src -like $script:breakSourceSuffix)) {{
        break outerLoop
    }}
    if ($script:failDestMatch -and ($Destination -like $script:failDestMatch) -and ($src -like $script:failSourceSuffix)) {{
        throw "Simulated move failure: $src -> $Destination"
    }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
}}

$script:noopRemoveTarget = $null
$script:noopOnlyAfterCommit = $false
function Remove-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [switch]$Recurse,
        [switch]$Force
    )
    $target = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    if ($script:noopRemoveTarget -and ($target -eq $script:noopRemoveTarget)) {{
        if (-not $script:noopOnlyAfterCommit -or -not (Test-Path -LiteralPath (Join-Path $target '.tg-activation-in-progress'))) {{
            return
        }}
    }}
    Microsoft.PowerShell.Management\\Remove-Item @PSBoundParameters
}}
function Get-ChildItem {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [switch]$Force
    )
    $target = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    $res = Microsoft.PowerShell.Management\\Get-ChildItem @PSBoundParameters
    if ($script:noopRemoveTarget -and $script:noopOnlyAfterCommit -and ($target -like "$($script:noopRemoveTarget)*") -and @($res).Count -eq 0 -and -not (Test-Path -LiteralPath (Join-Path $target '.tg-activation-in-progress'))) {{
        Set-Content -LiteralPath (Join-Path $target 'blocked.txt') -Value 'keep' -NoNewline
    }}
    return $res
}}

# A: break (bypassing catch) during backup phase
$script:breakSourceSuffix = '*\\bin'
$script:breakDestMatch = '*break_backup*.previous*'
:outerLoop do {{
    Commit-StagedManagedInstall -installDir '{cases["break_backup"][0]}' -stagingInstallDir '{cases["break_backup"][1]}' -backupInstallDir '{cases["break_backup"][2]}'
}} while ($false)
$script:breakSourceSuffix = $null
$script:breakDestMatch = $null

# B: break (bypassing catch) during promotion phase
$script:breakSourceSuffix = '*.installing\\bin'
$script:breakDestMatch = '*break_promo\\.tensor-grep*'
:outerLoop do {{
    Commit-StagedManagedInstall -installDir '{cases["break_promo"][0]}' -stagingInstallDir '{cases["break_promo"][1]}' -backupInstallDir '{cases["break_promo"][2]}'
}} while ($false)
$script:breakSourceSuffix = $null
$script:breakDestMatch = $null

# C: prior incomplete activation recovery before new attempt fails on backup
$priorFailed = $false
$script:failSourceSuffix = '*\\bin'
$script:failDestMatch = '*prior_incomplete*.previous*'
try {{
    Commit-StagedManagedInstall -installDir '{cases["prior_incomplete"][0]}' -stagingInstallDir '{cases["prior_incomplete"][1]}' -backupInstallDir '{cases["prior_incomplete"][2]}'
}} catch {{
    $priorFailed = $true
}}
$script:failSourceSuffix = $null
$script:failDestMatch = $null

# D: fail-closed pre-activation backup removal failure
$preRmFailed = $false
$script:noopRemoveTarget = '{cases["pre_rm_fail"][2]}'
$script:noopOnlyAfterCommit = $false
try {{
    Commit-StagedManagedInstall -installDir '{cases["pre_rm_fail"][0]}' -stagingInstallDir '{cases["pre_rm_fail"][1]}' -backupInstallDir '{cases["pre_rm_fail"][2]}'
}} catch {{
    $preRmFailed = $true
}}
$script:noopRemoveTarget = $null

# E: fail-closed post-commit backup removal failure
$postRmFailed = $false
$script:noopRemoveTarget = '{cases["post_rm_fail"][2]}'
$script:noopOnlyAfterCommit = $true
try {{
    Commit-StagedManagedInstall -installDir '{cases["post_rm_fail"][0]}' -stagingInstallDir '{cases["post_rm_fail"][1]}' -backupInstallDir '{cases["post_rm_fail"][2]}'
}} catch {{
    $postRmFailed = $true
}}
$script:noopRemoveTarget = $null
$script:noopOnlyAfterCommit = $false

Write-Output "RECOVER_FN:$hasRecoverFn;PRIOR:$priorFailed;PRE_RM:$preRmFailed;POST_RM:$postRmFailed"
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    for label in ("break_backup", "break_promo", "prior_incomplete"):
        inst, _, bak = cases[label]
        assert (inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv", label
        assert (inst / "bin" / "old.txt").read_text(encoding="utf-8") == "v1-bin", label
        assert (inst / "keys" / "evidence_ed25519.key").read_text(
            encoding="utf-8"
        ) == "PRIVATE-KEY-BYTES", label
        assert not (inst / ".venv" / "new.txt").exists(), label
        assert not bak.exists(), label

    assert "PRIOR:True" in proc.stdout
    assert "PRE_RM:True" in proc.stdout
    pre_inst, _, pre_bak = cases["pre_rm_fail"]
    assert (pre_inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"
    assert (pre_inst / "bin" / "old.txt").read_text(encoding="utf-8") == "v1-bin"
    assert (pre_bak / "stale.txt").read_text(encoding="utf-8") == "keep-me"

    assert "POST_RM:True" in proc.stdout
    post_inst, _, post_bak = cases["post_rm_fail"]
    assert (post_inst / ".venv" / "new.txt").read_text(encoding="utf-8") == "v2-venv"
    assert (post_inst / "bin" / "new.txt").read_text(encoding="utf-8") == "v2-bin"
    assert not (post_inst / ".venv" / "old.txt").exists()
    assert post_bak.exists()

    assert "RECOVER_FN:True" in proc.stdout
    ps1_text = _read_script("scripts/install.ps1")
    assert "$script:activationInProgress -and -not $script:activationCommitted" in ps1_text


def test_install_sh_commit_and_rollback_preserve_persistent_user_data() -> None:
    bash = _find_working_bash()
    if not bash:
        pytest.skip("bash not available")

    content = _read_script("scripts/install.sh")
    subdirs_match = re.search(r"^MANAGED_SUBDIRS=\(.*?\)$", content, re.MULTILINE)
    subdirs_decl = subdirs_match.group(0) if subdirs_match else ""
    activation_decls = "\n".join(re.findall(r"^ACTIVATION_[A-Z0-9_]+=.*$", content, re.MULTILINE))
    restore_fn = _extract_sh_function(content, "restore_previous_install")
    recover_fn = _extract_sh_function(content, "recover_incomplete_prior_activation")
    commit_fn = _extract_sh_function(content, "commit_staged_install")

    bash_script = f"""
set -euo pipefail
{activation_decls}
{subdirs_decl}
{restore_fn}
{recover_fn}
{commit_fn}

WORK_ROOT="$(mktemp -d)"
trap 'rm -rf "$WORK_ROOT"' EXIT

check_mode_600() {{
    local target="$1"
    case "$(uname -s)" in
        Linux)
            local mode
            mode="$(stat -c '%a' "$target")"
            [ "$mode" = "600" ] || {{ echo "FAIL: expected mode 600 on $target, got $mode" >&2; exit 1; }}
            ;;
        Darwin)
            local mode
            mode="$(stat -f '%Lp' "$target")"
            [ "$mode" = "600" ] || {{ echo "FAIL: expected mode 600 on $target, got $mode" >&2; exit 1; }}
            ;;
    esac
}}

seed_existing() {{
    local root="$1"
    mkdir -p "$root/.venv" "$root/bin" "$root/keys" "$root/models/potion-code-16M" "$root/custom"
    printf 'v1-venv' > "$root/.venv/old.txt"
    printf 'v1-bin' > "$root/bin/old.txt"
    printf 'PRIVATE-KEY-BYTES' > "$root/keys/evidence_ed25519.key"
    chmod 0600 "$root/keys/evidence_ed25519.key"
    printf 'MODEL-WEIGHTS' > "$root/models/potion-code-16M/w.bin"
    printf 'USER-NOTE' > "$root/custom/note.txt"
}}

seed_staging() {{
    local root="$1"
    mkdir -p "$root/.venv" "$root/bin"
    printf 'v2-venv' > "$root/.venv/new.txt"
    printf 'v2-bin' > "$root/bin/new.txt"
}}

assert_persistent() {{
    local root="$1"
    local label="$2"
    [ -f "$root/keys/evidence_ed25519.key" ] || {{ echo "FAIL: persistent key missing ($label)" >&2; exit 1; }}
    [ "$(cat "$root/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ] || {{ echo "FAIL: key contents altered ($label)" >&2; exit 1; }}
    check_mode_600 "$root/keys/evidence_ed25519.key"
    [ "$(cat "$root/models/potion-code-16M/w.bin")" = "MODEL-WEIGHTS" ] || {{ echo "FAIL: model missing/altered ($label)" >&2; exit 1; }}
    [ "$(cat "$root/custom/note.txt")" = "USER-NOTE" ] || {{ echo "FAIL: custom file missing/altered ($label)" >&2; exit 1; }}
}}

# 1. Fresh install
INSTALL_DIR="$WORK_ROOT/fresh/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
seed_staging "$STAGING_INSTALL_DIR"
commit_staged_install
[ "$(cat "$INSTALL_DIR/.venv/new.txt")" = "v2-venv" ] || {{ echo "FAIL: fresh .venv missing" >&2; exit 1; }}
[ "$(cat "$INSTALL_DIR/bin/new.txt")" = "v2-bin" ] || {{ echo "FAIL: fresh bin missing" >&2; exit 1; }}
[ ! -e "$STAGING_INSTALL_DIR" ] && [ ! -e "$BACKUP_INSTALL_DIR" ]

# 2. Upgrade with persistent user data
INSTALL_DIR="$WORK_ROOT/upgrade/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
seed_existing "$INSTALL_DIR"
seed_staging "$STAGING_INSTALL_DIR"
commit_staged_install
assert_persistent "$INSTALL_DIR" "upgrade"
[ "$(cat "$INSTALL_DIR/.venv/new.txt")" = "v2-venv" ] && [ ! -e "$INSTALL_DIR/.venv/old.txt" ]
[ "$(cat "$INSTALL_DIR/bin/new.txt")" = "v2-bin" ] && [ ! -e "$INSTALL_DIR/bin/old.txt" ]
[ ! -e "$STAGING_INSTALL_DIR" ] && [ ! -e "$BACKUP_INSTALL_DIR" ]

# 3. Failed-promotion rollback
FAIL_MOVE_SRC=""
FAIL_MOVE_DST=""
mv() {{
    if [ -n "$FAIL_MOVE_SRC" ] && [ -n "$FAIL_MOVE_DST" ]; then
        case "$1:$2" in
            $FAIL_MOVE_SRC:$FAIL_MOVE_DST)
                return 1
                ;;
        esac
    fi
    command mv "$@"
}}

INSTALL_DIR="$WORK_ROOT/promo_fail/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
seed_existing "$INSTALL_DIR"
seed_staging "$STAGING_INSTALL_DIR"
FAIL_MOVE_SRC="$STAGING_INSTALL_DIR/bin"
FAIL_MOVE_DST="$INSTALL_DIR/bin"
if commit_staged_install; then
    echo "FAIL: expected promotion failure" >&2
    exit 1
fi
FAIL_MOVE_SRC=""
FAIL_MOVE_DST=""
assert_persistent "$INSTALL_DIR" "promo_rollback"
[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || {{ echo "FAIL: .venv not restored on promo fail" >&2; exit 1; }}
[ "$(cat "$INSTALL_DIR/bin/old.txt")" = "v1-bin" ] || {{ echo "FAIL: bin not restored on promo fail" >&2; exit 1; }}
[ ! -e "$INSTALL_DIR/.venv/new.txt" ] && [ ! -e "$BACKUP_INSTALL_DIR" ]

# 4. Failed-backup rollback
INSTALL_DIR="$WORK_ROOT/backup_fail/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
seed_existing "$INSTALL_DIR"
seed_staging "$STAGING_INSTALL_DIR"
FAIL_MOVE_SRC="$INSTALL_DIR/bin"
FAIL_MOVE_DST="./bin"
if commit_staged_install; then
    echo "FAIL: expected backup failure" >&2
    exit 1
fi
FAIL_MOVE_SRC=""
FAIL_MOVE_DST=""
assert_persistent "$INSTALL_DIR" "backup_rollback"
[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || {{ echo "FAIL: .venv not restored on backup fail" >&2; exit 1; }}
[ "$(cat "$INSTALL_DIR/bin/old.txt")" = "v1-bin" ] || {{ echo "FAIL: bin lost on backup fail" >&2; exit 1; }}
[ ! -e "$BACKUP_INSTALL_DIR" ]
"""
    proc = subprocess.run(
        [bash, "-s"],
        input=bash_script.replace("\r\n", "\n").encode("utf-8"),
        capture_output=True,
        timeout=30,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, (
        f"bash failed (rc={proc.returncode}):\nstdout:\n{stdout}\nstderr:\n{stderr}"
    )


def test_install_sh_interruption_and_incomplete_prior_backup_recovery() -> None:
    bash = _find_working_bash()
    if not bash:
        pytest.skip("bash not available")

    content = _read_script("scripts/install.sh")
    subdirs_match = re.search(r"^MANAGED_SUBDIRS=\(.*?\)$", content, re.MULTILINE)
    subdirs_decl = subdirs_match.group(0) if subdirs_match else ""
    activation_decls = "\n".join(re.findall(r"^ACTIVATION_[A-Z0-9_]+=.*$", content, re.MULTILINE))
    trap_lines = "\n".join(re.findall(r"^trap .*$", content, re.MULTILINE))
    restore_dir_fn = _extract_sh_function(content, "restore_original_dir")
    restore_fn = _extract_sh_function(content, "restore_previous_install")
    recover_match = re.search(
        r"^recover_incomplete_prior_activation\(\)\s*\{.*?^\}", content, re.MULTILINE | re.DOTALL
    )
    recover_fn = recover_match.group(0) if recover_match else ""
    commit_fn = _extract_sh_function(content, "commit_staged_install")

    preamble = f"""
set -e
ORIGINAL_DIR="$(pwd)"
UV_TMP_DIR=""
{activation_decls}
{subdirs_decl}
{restore_dir_fn}
{restore_fn}
{recover_fn}
{commit_fn}
{trap_lines}
"""

    bash_script = f"""
set -euo pipefail
WORK_ROOT="$(mktemp -d)"
trap 'rm -rf "$WORK_ROOT"' EXIT

seed_v1() {{
    local root="$1"
    mkdir -p "$root/.venv" "$root/bin" "$root/keys"
    printf 'v1-venv' > "$root/.venv/old.txt"
    printf 'v1-bin' > "$root/bin/old.txt"
    printf 'PRIVATE-KEY-BYTES' > "$root/keys/evidence_ed25519.key"
}}

seed_v2() {{
    local root="$1"
    mkdir -p "$root/.venv" "$root/bin"
    printf 'v2-venv' > "$root/.venv/new.txt"
    printf 'v2-bin' > "$root/bin/new.txt"
}}

PREAMBLE_FILE="$WORK_ROOT/preamble.sh"
cat << 'EOF_PREAMBLE' > "$PREAMBLE_FILE"
{preamble}
EOF_PREAMBLE

# Subcase A: SIGINT during backup phase
A_INST="$WORK_ROOT/a/.tensor-grep"; A_STG="$A_INST.installing"; A_BAK="$A_INST.previous"
seed_v1 "$A_INST"; seed_v2 "$A_STG"
set +e
bash -c '
source "$1"; INSTALL_DIR="$2"; STAGING_INSTALL_DIR="$3"; BACKUP_INSTALL_DIR="$4"
mv() {{ [ "$1" = "$INSTALL_DIR/bin" ] && {{ [ "$2" = "$BACKUP_INSTALL_DIR/bin" ] || [ "$2" = "./bin" ]; }} && kill -INT $$; command mv "$@"; }}
commit_staged_install
' _ "$PREAMBLE_FILE" "$A_INST" "$A_STG" "$A_BAK"
[ "$?" -ne 0 ] || {{ echo "FAIL A: expected non-zero rc" >&2; exit 1; }}
set -e
[ "$(cat "$A_INST/.venv/old.txt" 2>/dev/null || true)" = "v1-venv" ] || {{ echo "FAIL A: .venv not restored" >&2; exit 1; }}
[ "$(cat "$A_INST/bin/old.txt" 2>/dev/null || true)" = "v1-bin" ] || {{ echo "FAIL A: bin lost" >&2; exit 1; }}
[ "$(cat "$A_INST/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ]
[ ! -e "$A_STG" ] && [ ! -e "$A_BAK" ]

# Subcase B: SIGINT during promotion phase
B_INST="$WORK_ROOT/b/.tensor-grep"; B_STG="$B_INST.installing"; B_BAK="$B_INST.previous"
seed_v1 "$B_INST"; seed_v2 "$B_STG"
set +e
bash -c '
source "$1"; INSTALL_DIR="$2"; STAGING_INSTALL_DIR="$3"; BACKUP_INSTALL_DIR="$4"
mv() {{ [ "$1" = "$STAGING_INSTALL_DIR/bin" ] && [ "$2" = "$INSTALL_DIR/bin" ] && kill -INT $$; command mv "$@"; }}
commit_staged_install
' _ "$PREAMBLE_FILE" "$B_INST" "$B_STG" "$B_BAK"
[ "$?" -ne 0 ] || {{ echo "FAIL B: expected non-zero rc" >&2; exit 1; }}
set -e
[ "$(cat "$B_INST/.venv/old.txt" 2>/dev/null || true)" = "v1-venv" ] || {{ echo "FAIL B: .venv not restored" >&2; exit 1; }}
[ "$(cat "$B_INST/bin/old.txt" 2>/dev/null || true)" = "v1-bin" ] || {{ echo "FAIL B: bin not restored" >&2; exit 1; }}
[ ! -e "$B_INST/.venv/new.txt" ] && [ "$(cat "$B_INST/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ]
[ ! -e "$B_STG" ] && [ ! -e "$B_BAK" ]

# Subcase C: Incomplete prior activation recovery before new attempt
C_INST="$WORK_ROOT/c/.tensor-grep"; C_STG="$C_INST.installing"; C_BAK="$C_INST.previous"
mkdir -p "$C_INST/bin" "$C_INST/keys" "$C_BAK/.venv"
printf 'v1-bin' > "$C_INST/bin/old.txt"; printf 'PRIVATE-KEY-BYTES' > "$C_INST/keys/evidence_ed25519.key"
printf 'v1-venv' > "$C_BAK/.venv/old.txt"; printf 'backup\n' > "$C_BAK/.tg-activation-in-progress"
seed_v2 "$C_STG"
set +e
bash -c '
source "$1"; INSTALL_DIR="$2"; STAGING_INSTALL_DIR="$3"; BACKUP_INSTALL_DIR="$4"
mv() {{ [ "$1" = "$INSTALL_DIR/bin" ] && {{ [ "$2" = "$BACKUP_INSTALL_DIR/bin" ] || [ "$2" = "./bin" ]; }} && return 1; command mv "$@"; }}
commit_staged_install
' _ "$PREAMBLE_FILE" "$C_INST" "$C_STG" "$C_BAK"
[ "$?" -ne 0 ] || {{ echo "FAIL C: expected failure on backup move" >&2; exit 1; }}
set -e
[ "$(cat "$C_INST/.venv/old.txt" 2>/dev/null || true)" = "v1-venv" ] || {{ echo "FAIL C: prior .venv not recovered" >&2; exit 1; }}
[ "$(cat "$C_INST/bin/old.txt")" = "v1-bin" ] && [ "$(cat "$C_INST/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ]

# Subcase D: Fail-closed pre-activation backup removal failure
D_INST="$WORK_ROOT/d/.tensor-grep"; D_STG="$D_INST.installing"; D_BAK="$D_INST.previous"
seed_v1 "$D_INST"; seed_v2 "$D_STG"; mkdir -p "$D_BAK"; printf 'keep-me' > "$D_BAK/stale.txt"
set +e
bash -c '
source "$1"; INSTALL_DIR="$2"; STAGING_INSTALL_DIR="$3"; BACKUP_INSTALL_DIR="$4"
rm() {{ for arg in "$@"; do [ "$arg" = "$BACKUP_INSTALL_DIR" ] && return 1; done; command rm "$@"; }}
commit_staged_install
' _ "$PREAMBLE_FILE" "$D_INST" "$D_STG" "$D_BAK"
[ "$?" -ne 0 ] || {{ echo "FAIL D: expected pre-activation backup rm failure" >&2; exit 1; }}
set -e
[ "$(cat "$D_INST/.venv/old.txt")" = "v1-venv" ] && [ "$(cat "$D_INST/bin/old.txt")" = "v1-bin" ] && [ "$(cat "$D_BAK/stale.txt")" = "keep-me" ]

# Subcase E: Fail-closed post-commit backup removal failure
E_INST="$WORK_ROOT/e/.tensor-grep"; E_STG="$E_INST.installing"; E_BAK="$E_INST.previous"
seed_v1 "$E_INST"; seed_v2 "$E_STG"
set +e
bash -c '
source "$1"; INSTALL_DIR="$2"; STAGING_INSTALL_DIR="$3"; BACKUP_INSTALL_DIR="$4"
rm() {{ for arg in "$@"; do [ "$arg" = "$BACKUP_INSTALL_DIR" ] && [ ! -e "$BACKUP_INSTALL_DIR/.tg-activation-in-progress" ] && return 1; done; command rm "$@"; }}
rmdir() {{ for arg in "$@"; do case "$arg" in "$BACKUP_INSTALL_DIR"*) [ ! -e "$arg/.tg-activation-in-progress" ] && return 1 ;; esac; done; command rmdir "$@"; }}
commit_staged_install
' _ "$PREAMBLE_FILE" "$E_INST" "$E_STG" "$E_BAK"
[ "$?" -ne 0 ] || {{ echo "FAIL E: expected post-commit backup rm failure" >&2; exit 1; }}
set -e
[ "$(cat "$E_INST/.venv/new.txt")" = "v2-venv" ] && [ "$(cat "$E_INST/bin/new.txt")" = "v2-bin" ]
[ ! -e "$E_INST/.venv/old.txt" ] && [ -d "$E_BAK" ]
"""
    proc = subprocess.run(
        [bash, "-s"],
        input=bash_script.replace("\r\n", "\n").encode("utf-8"),
        capture_output=True,
        timeout=30,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, (
        f"bash failed (rc={proc.returncode}):\nstdout:\n{stdout}\nstderr:\n{stderr}"
    )
    assert recover_fn != "", "recover_incomplete_prior_activation missing from scripts/install.sh"
