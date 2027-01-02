<#
.SYNOPSIS
    Installs Tensor-Grep with automatic GPU detection and Python 3.12 isolation via uv.
#>

param(
    [string]$Version = "",
    [switch]$VerifyCosign,
    [switch]$Help
)

if ($Help) {
    Write-Host @"
tensor-grep installer (Windows)

Usage:
  install.ps1 [-Version <VER>] [-VerifyCosign] [-Help]

Options:
  -Version <VER>   Install a specific version-pinned release (e.g. 2.1.46)
  -VerifyCosign    Require Cosign Sigstore bundle verification (fails if cosign missing)
  -Help            Show this help message and exit

Environment:
  TENSOR_GREP_VERSION        Version to install (pinned tag v<VER>)
  TENSOR_GREP_CHANNEL        stable (PyPI + release tag) or tag (git tag v<VER>)
  TENSOR_GREP_VERIFY_COSIGN  1/true to require Cosign verification
"@
    exit 0
}

$ErrorActionPreference = "Stop"
$originalPath = (Get-Location).Path
$originalProcessPath = $env:Path
$pinnedReleaseVersion = "2.1.46"
$installChannel = if ($env:TENSOR_GREP_CHANNEL) { $env:TENSOR_GREP_CHANNEL } else { "stable" }
$requestedVersion = if ($Version) { $Version } else { $env:TENSOR_GREP_VERSION }
$requireCosign = $VerifyCosign -or ($env:TENSOR_GREP_VERIFY_COSIGN -in @("1", "true", "TRUE"))

try {
    if ([Enum]::IsDefined([Net.SecurityProtocolType], "Tls13")) {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]"Tls12, Tls13"
    } else {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    }
} catch {
    # Ignore if ServicePointManager is unavailable; Invoke-HttpsDownload also sets -SslProtocol on PS 7+.
}
if ($PSVersionTable.PSEdition -ne "Core") {
    # Started below PowerShell 7, Windows PowerShell finds 7's modules first. Then Get-FileHash is missing,
    # and so is Expand-Archive under the default script policy.
    Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Utility", "$PSHOME\Modules\Microsoft.PowerShell.Archive"
}

function Convert-ToMsysPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    $normalizedPath = $Path -replace '\\', '/'
    if ($normalizedPath -match '^([A-Za-z]):/(.*)$') {
        return "/$($Matches[1].ToLowerInvariant())/$($Matches[2])"
    }
    return $normalizedPath
}

function Convert-ToWslPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    $normalizedPath = $Path -replace '\\', '/'
    if ($normalizedPath -match '^([A-Za-z]):/(.*)$') {
        return "/mnt/$($Matches[1].ToLowerInvariant())/$($Matches[2])"
    }
    return $normalizedPath
}

function Write-AsciiFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Value
    )

    [System.IO.File]::WriteAllText($Path, $Value, [System.Text.Encoding]::ASCII)
}

function Write-Utf8NoBomFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Value
    )

    [System.IO.File]::WriteAllText($Path, $Value, [System.Text.UTF8Encoding]::new($false))
}

function Write-BashFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Value
    )

    # WSL bash treats CR in shebangs or final "$@" lines as syntax or argv bytes.
    $lfValue = ($Value -replace "`r`n", "`n") -replace "`r", "`n"
    Write-Utf8NoBomFile -Path $Path -Value $lfValue
}

function Invoke-CheckedNativeCommand {
    param(
        [Parameter(Mandatory = $true)][string]$Description,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )

    & $Command | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE"
    }
}

function Resolve-NativeFrontdoorAssetCandidates {
    param(
        [Parameter(Mandatory = $true)][string]$hardwareFlag
    )

    $requestedFlavor = $env:TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR
    if (!$requestedFlavor) {
        $requestedFlavor = $env:TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR
    }
    $requestedFlavor = if ($requestedFlavor) { $requestedFlavor.ToLowerInvariant() } else { "cpu" }
    $candidates = @()
    if ($requestedFlavor -eq "nvidia" -or $requestedFlavor -eq "cuda") {
        $candidates += "tg-windows-amd64-nvidia.exe"
    } elseif ($requestedFlavor -ne "cpu") {
        Write-Warning "Unknown native front-door asset flavor '$requestedFlavor'; using CPU asset."
    }
    $candidates += "tg-windows-amd64-cpu.exe"
    return $candidates | Select-Object -Unique
}

function Get-ExpectedAssetSha256 {
    # Look up the published sha256 for an asset in a CHECKSUMS.txt ("<sha256>  <asset>").
    param(
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$checksumsPath,
        [Parameter(Mandatory = $true)][string]$assetName
    )
    if ([string]::IsNullOrEmpty($checksumsPath) -or -not (Test-Path -LiteralPath $checksumsPath)) {
        return ""
    }
    foreach ($line in Get-Content -LiteralPath $checksumsPath) {
        $parts = ($line.Trim() -split '\s+')
        if ($parts.Count -ge 2 -and $parts[-1] -eq $assetName) {
            return $parts[0].ToLower()
        }
    }
    return ""
}

function Assert-HttpsUrl {
    param(
        [Parameter(Mandatory = $true)][string]$Url
    )

    $parsedUri = $null
    if (-not [System.Uri]::TryCreate($Url, [System.UriKind]::Absolute, [ref]$parsedUri) -or
        $parsedUri.Scheme -ne [System.Uri]::UriSchemeHttps) {
        throw "Refusing non-HTTPS download URL: $Url"
    }
}

function Invoke-HttpsDownload {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$OutFile,
        [int]$MaxRedirects = 5
    )

    $currentUrl = $Url
    $iwrCmd = Get-Command Invoke-WebRequest
    $useSslProtocol = $iwrCmd.Parameters.ContainsKey("SslProtocol")
    $sslProtocolValue = "Tls12"
    if ($useSslProtocol) {
        $sslParamType = $iwrCmd.Parameters["SslProtocol"].ParameterType
        if ($sslParamType.IsEnum -and [Enum]::IsDefined($sslParamType, "Tls13")) {
            $sslProtocolValue = "Tls12, Tls13"
        }
    }
    $useHttpWebRequest = $PSVersionTable.PSVersion.Major -lt 6
    for ($hop = 0; $hop -le $MaxRedirects; $hop++) {
        Assert-HttpsUrl -Url $currentUrl
        $redirectLocation = $null
        $statusCode = 0
        if ($useHttpWebRequest) {
            # Windows PowerShell 5.1 throws MaximumRedirectExceeded without Exception.Response when
            # Invoke-WebRequest uses -MaximumRedirection 0, so use HttpWebRequest directly.
            $request = [System.Net.HttpWebRequest]::Create($currentUrl)
            $request.AllowAutoRedirect = $false
            $request.Method = "GET"
            $webResponse = $null
            try {
                try {
                    $webResponse = [System.Net.HttpWebResponse]$request.GetResponse()
                } catch [System.Net.WebException] {
                    if ($null -eq $_.Exception.Response) {
                        throw
                    }
                    $webResponse = [System.Net.HttpWebResponse]$_.Exception.Response
                }
                $statusCode = [int]$webResponse.StatusCode
                if ($statusCode -in @(301, 302, 303, 307, 308)) {
                    $redirectLocation = $webResponse.Headers["Location"]
                } elseif ($statusCode -ge 200 -and $statusCode -lt 300) {
                    $inStream = $webResponse.GetResponseStream()
                    $outStream = [System.IO.File]::Create($OutFile)
                    try {
                        $inStream.CopyTo($outStream)
                    } finally {
                        $outStream.Dispose()
                        if ($null -ne $inStream) { $inStream.Dispose() }
                    }
                    return
                } else {
                    throw "HTTP error $statusCode downloading $currentUrl"
                }
            } finally {
                if ($null -ne $webResponse) { $webResponse.Close() }
            }
        } else {
            $invokeParams = @{
                Uri                = $currentUrl
                OutFile            = $OutFile
                MaximumRedirection = 0
            }
            if ($useSslProtocol) {
                $invokeParams["SslProtocol"] = $sslProtocolValue
            }
            try {
                $response = Invoke-WebRequest @invokeParams
                $statusCode = if ($response -and ($null -ne $response.StatusCode)) { [int]$response.StatusCode } else { 200 }
                if ($statusCode -in @(301, 302, 303, 307, 308)) {
                    $redirectLocation = $response.Headers["Location"]
                    if ($redirectLocation -is [array]) {
                        $redirectLocation = $redirectLocation[0]
                    }
                } else {
                    return
                }
            } catch {
                $resp = $_.Exception.Response
                if ($null -eq $resp) {
                    throw
                }
                $statusCode = [int]$resp.StatusCode
                if ($statusCode -notin @(301, 302, 303, 307, 308)) {
                    throw
                }
                if ($resp.Headers -is [System.Net.Http.Headers.HttpResponseHeaders]) {
                    if ($resp.Headers.Location) {
                        $redirectLocation = $resp.Headers.Location.OriginalString
                    } else {
                        $locValues = $null
                        if ($resp.Headers.TryGetValues("Location", [ref]$locValues)) {
                            $redirectLocation = $locValues | Select-Object -First 1
                        }
                    }
                } else {
                    $redirectLocation = $resp.Headers["Location"]
                }
            }
        }

        Remove-Item -LiteralPath $OutFile -Force -ErrorAction SilentlyContinue
        if ($hop -ge $MaxRedirects) {
            throw "Too many HTTP redirects (max $MaxRedirects) downloading $Url"
        }
        if ([string]::IsNullOrWhiteSpace([string]$redirectLocation)) {
            throw "Redirect response ($statusCode) missing Location header for $currentUrl"
        }
        $nextUri = [System.Uri]::new([System.Uri]::new($currentUrl), [string]$redirectLocation)
        $currentUrl = $nextUri.AbsoluteUri
        Assert-HttpsUrl -Url $currentUrl
    }
}

function Test-CosignSignature {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$BundleUrl,
        [Parameter(Mandatory = $true)][string]$BundleTempPath,
        [Parameter(Mandatory = $true)][bool]$RequireCosign
    )

    $cosignCmd = Get-Command cosign -ErrorAction SilentlyContinue
    if (-not $cosignCmd) {
        if ($RequireCosign) {
            throw "-VerifyCosign requested but 'cosign' is not installed on PATH."
        }
        Write-Warning "'cosign' not found on PATH; skipping Cosign Sigstore signature verification (SHA-256 checksum still enforced). Pass -VerifyCosign or set TENSOR_GREP_VERIFY_COSIGN=1 to enforce."
        return
    }
    Invoke-HttpsDownload -Url $BundleUrl -OutFile $BundleTempPath
    $oidcIssuer = "https://token.actions.githubusercontent.com"
    $certIdentity = "https://github.com/oimiragieo/tensor-grep/.github/workflows/ci.yml@refs/heads/main"
    & $cosignCmd.Source verify-blob `
        --bundle $BundleTempPath `
        --certificate-identity $certIdentity `
        --certificate-oidc-issuer $oidcIssuer `
        $FilePath | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Cosign Sigstore bundle verification FAILED for $FilePath"
    }
    Write-Host "      Cosign Sigstore bundle verified OK."
}

function Install-NativeFrontdoorBinary {
    param(
        [Parameter(Mandatory = $true)][string]$frontdoorDir,
        [Parameter(Mandatory = $true)][string]$installedVersion,
        [Parameter(Mandatory = $true)][string]$installChannel,
        [Parameter(Mandatory = $true)][string]$hardwareFlag
    )

    $nativeFrontdoorPath = Join-Path $frontdoorDir "tg.exe"
    $script:TensorGrepNativeFrontdoorFlavor = "cpu"
    $script:TensorGrepNativeFrontdoorAssetName = ""

    # Compare each downloaded asset with the release's CHECKSUMS.txt before use. The
    # unsigned manifest checks consistency only; an attacker who can replace both the
    # asset and manifest can still install arbitrary code (audit S4). Failure to fetch
    # it means the native front door is skipped (fail closed to the Python wrapper).
    $checksumsPath = Join-Path $frontdoorDir "CHECKSUMS.txt"
    $checksumsUrl = "https://github.com/oimiragieo/tensor-grep/releases/download/v$installedVersion/CHECKSUMS.txt"
    try {
        Invoke-HttpsDownload -Url $checksumsUrl -OutFile $checksumsPath
    } catch {
        $checksumsPath = ""
        Write-Warning "Could not fetch CHECKSUMS.txt; native front door will be skipped (Python fallback). Error: $_"
    }

    $nativeAssetCandidates = Resolve-NativeFrontdoorAssetCandidates -hardwareFlag $hardwareFlag
    foreach ($nativeAssetName in $nativeAssetCandidates) {
        $nativeDownloadUrl = "https://github.com/oimiragieo/tensor-grep/releases/download/v$installedVersion/$nativeAssetName"
        $nativeTempPath = "$nativeFrontdoorPath.download"
        $nativeBundlePath = "$nativeFrontdoorPath.sigstore.json"
        $nativeFlavor = if ($nativeAssetName -match "nvidia") { "nvidia" } else { "cpu" }
        Write-Host "      Downloading native tg front door asset flavor ${nativeFlavor}: $nativeAssetName"
        try {
            Invoke-HttpsDownload -Url $nativeDownloadUrl -OutFile $nativeTempPath
            $expectedSha = Get-ExpectedAssetSha256 -checksumsPath $checksumsPath -assetName $nativeAssetName
            $actualSha = (Get-FileHash -LiteralPath $nativeTempPath -Algorithm SHA256).Hash.ToLower()
            if ([string]::IsNullOrEmpty($expectedSha)) {
                throw "no published checksum for $nativeAssetName; refusing to trust the download"
            }
            if ($expectedSha -ne $actualSha) {
                throw "checksum MISMATCH for $nativeAssetName (expected $expectedSha, got $actualSha)"
            }
            $cosignVerified = $false
            Test-CosignSignature `
                -FilePath $nativeTempPath `
                -BundleUrl "$nativeDownloadUrl.sigstore.json" `
                -BundleTempPath $nativeBundlePath `
                -RequireCosign $requireCosign
            $cosignVerified = $true
            Remove-Item -LiteralPath $nativeBundlePath -Force -ErrorAction SilentlyContinue
            Move-Item -LiteralPath $nativeTempPath -Destination $nativeFrontdoorPath -Force
            & $nativeFrontdoorPath --version | Out-Host
            if ($LASTEXITCODE -ne 0) {
                throw "native tg front door smoke test failed"
            }
            $script:TensorGrepNativeFrontdoorFlavor = $nativeFlavor
            $script:TensorGrepNativeFrontdoorAssetName = $nativeAssetName
            Write-Host "      Native tg front door installed: $nativeFrontdoorPath (asset flavor: $nativeFlavor)"
            return $nativeFrontdoorPath
        } catch {
            Remove-Item -LiteralPath $nativeTempPath -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $nativeFrontdoorPath -Force -ErrorAction SilentlyContinue
            if ($requireCosign -and -not $cosignVerified) {
                throw
            }
            if ($nativeFlavor -eq "nvidia" -and ($nativeAssetCandidates -contains "tg-windows-amd64-cpu.exe")) {
                Write-Warning (
                    "Falling back to CPU native tg front-door asset after NVIDIA asset failed. " +
                    "Expected asset: $nativeDownloadUrl. Error: $_"
                )
                continue
            }
            Write-Warning (
                "Native tg front-door download failed; falling back to Python wrapper. " +
                "Expected asset: $nativeDownloadUrl. Error: $_"
            )
        }
    }
    return $nativeFrontdoorPath
}

function Remove-StalePythonPackageLauncher {
    param(
        [Parameter(Mandatory = $true)][string]$candidatePath
    )

    $candidateDir = Split-Path -Parent $candidatePath
    if ((Split-Path -Leaf $candidateDir) -ne "Scripts") {
        return $false
    }
    # Start no Python for a foreign tg. Another package may also have overwritten the file that pip
    # still lists as ours, and pip would delete it.
    try {
        if (((Get-Item -LiteralPath $candidatePath).Length -gt 2MB) -or
            !([System.IO.File]::ReadAllText($candidatePath).Contains("tensor_grep"))) {
            return $false
        }
    } catch {
        return $false
    }

    $pythonExe = Join-Path (Split-Path -Parent $candidateDir) "python.exe"
    try {
        if (!(Test-Path -LiteralPath $pythonExe -ErrorAction Stop)) {
            return $false
        }
        $packageInfo = & $pythonExe -m pip show -f tensor-grep 2>$null
    } catch {
        return $false
    }
    if (!$packageInfo) {
        return $false
    }
    $packageLocation = $null
    $candidateOwnedByPackage = $false
    try {
        $resolvedCandidate = (Resolve-Path -LiteralPath $candidatePath -ErrorAction Stop).Path
    } catch {
        return $false
    }
    foreach ($packageLine in $packageInfo) {
        if ($packageLine -match '^Location:\s*(.+)$') {
            $packageLocation = $Matches[1].Trim()
            continue
        }
        if (!$packageLocation) {
            continue
        }
        $packageFile = $packageLine.Trim()
        if (!$packageFile -or $packageFile -eq "Files:") {
            continue
        }
        try {
            $resolvedPackageFile = (Resolve-Path -LiteralPath (Join-Path $packageLocation $packageFile) -ErrorAction Stop).Path
        } catch {
            continue
        }
        if ($resolvedPackageFile.ToLowerInvariant() -eq $resolvedCandidate.ToLowerInvariant()) {
            $candidateOwnedByPackage = $true
            break
        }
    }
    if (!$candidateOwnedByPackage) {
        return $false
    }

    Write-Host "Attempting to uninstall stale tensor-grep package that owns PATH launcher: $candidatePath"
    try {
        & $pythonExe -m pip uninstall -y tensor-grep | Out-Host
        if ($LASTEXITCODE -ne 0) {
            return $false
        }
        if (Test-Path -LiteralPath $candidatePath -ErrorAction Stop) {
            Remove-Item -LiteralPath $candidatePath -Force -ErrorAction Stop
        }
        Write-Host "Removed stale tensor-grep Python package from PATH owner: $pythonExe"
        return $true
    } catch {
        return $false
    }
}

function Test-TensorGrepLauncher {
    param(
        [Parameter(Mandatory = $true)][string]$CandidatePath,
        [Parameter(Mandatory = $true)][string]$VersionLine
    )

    if ($VersionLine.StartsWith("tensor-grep ")) {
        return $true
    }
    if (!$VersionLine.StartsWith("tg ")) {
        return $false
    }
    try {
        $helpProbe = Invoke-BridgeVersionProbe -ExecutablePath $CandidatePath -Arguments "--help" -TimeoutMs 5000
        if ($helpProbe.TimedOut -or ($helpProbe.ExitCode -ne 0) -or !$helpProbe.Stdout) {
            return $false
        }
        $helpText = (($helpProbe.Stdout -split "`r?`n") | Select-Object -First 64) -join "`n"
        if ($helpText -match "tensor-grep") {
            return $true
        }
        return (
            ($helpText -match "Search code, follow symbols") -and
            ($helpText -match "blast-radius") -and
            ($helpText -match "diff-impact")
        )
    } catch {
        return $false
    }
}

function Test-ManagedTextShim {
    param([Parameter(Mandatory = $true)][string]$Path)

    # Ours only when every non-blank line is one some version of this installer wrote, and at least
    # one of them names our install. A link never is.
    $ownLine = '^("{win}\\(\.venv\\Scripts\\tg\.exe|bin\\tg\.cmd)" %\*' +
        '|"{win}\\\.venv\\Scripts\\python\.exe" -X utf8 "{win}\\bin\\tg-cmd-bridge\.py"' +
        '|set "?TG_SIDECAR_PYTHON={win}\\\.venv\\Scripts\\python\.exe"?' +
        '|& ("|\(Join-Path \$PSScriptRoot "){win}\\bin\\tg\.ps1"\)? @args' +
        '|"{nix}/(bin/tg"|\.venv/Scripts/python\.exe" -X utf8 -m tensor_grep) "\$@"' +
        '|    TG_(PYTHON|FRONTDOOR)="{nix}/(\.venv/Scripts/python\.exe|bin/tg)")$'
    # {win}/{nix}: this install, also in the ASCII older installers wrote, or the relative form.
    $dirs = @($installDir, [System.Text.Encoding]::ASCII.GetString([System.Text.Encoding]::ASCII.GetBytes($installDir)))
    $win = '(' + (@($dirs | ForEach-Object { [regex]::Escape($_) }) -join '|') + '|(%~dp0)?(\.\.\\){1,2}\.tensor-grep)'
    $nix = '(' + (@($dirs | ForEach-Object { [regex]::Escape((Convert-ToMsysPath $_)); [regex]::Escape((Convert-ToWslPath $_)) }) -join '|') + ')'
    # Recognises old shims' WSL probe line; this installer no longer writes one.
    $fixedLine = '^(@echo off|setlocal( DisableDelayedExpansion)?|shift|goto tg_arg_loop|:tg_arg_(loop|keep|done)' +
        '|set /a TG_CMD_SHIM_ARGC(=0|\+=1)|set "TG_CMD_SHIM_ARG_%TG_CMD_SHIM_ARGC%=%~1"|if \[%1\]==\[\] goto tg_arg_done' +
        '|if (not )?"%~1"=="" goto tg_arg_(done|keep)|"%TG_SIDECAR_PYTHON%"( -I)? -X utf8 "%TG_CMD_BRIDGE%"' +
        '|(set|export) PYTHON(UTF8=1|IOENCODING=utf-8)|(set|export) TG_NATIVE_FRONTDOOR_(REQUESTED_)?FLAVOR="?[a-z]*"?' +
        '|set "?TG_(NATIVE_TG_BINARY|CMD_BRIDGE)={win}\\bin\\tg(\.exe|-cmd-bridge\.py)"?' +
        '|#!/usr/bin/env bash|else|fi|exit \$LASTEXITCODE|if grep -qi \w+ /proc/\w+ 2>/dev/null; then' +
        '|if \[ -f "({nix}/\.venv/Scripts/python\.exe|\$TG_NATIVE)" \]; then' +
        '|    TG_NATIVE="{nix}/bin/tg\.exe"|(    )?export TG_(SIDECAR_PYTHON|NATIVE_TG_BINARY)="\$TG_(PYTHON|NATIVE)"|\[ -f "\$TG_NATIVE_TG_BINARY" \] \|\| unset TG_NATIVE_TG_BINARY' +
        '|(    )?exec "\$TG_(NATIVE|PYTHON|FRONTDOOR)"(( -I)? -X utf8 -m tensor_grep)? "\$@")$'
    $ownLine, $fixedLine = @($ownLine, $fixedLine) | ForEach-Object { $_.Replace('{win}', $win).Replace('{nix}', $nix) }
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if ($item.PSIsContainer -or ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -or ($item.Length -gt 65536)) {
            return $false
        }
        $lines = @([System.IO.File]::ReadAllText($item.FullName) -split "`r?`n" -match '\S')
        return (@($lines -match $ownLine).Count -gt 0) -and (@($lines -notmatch "$ownLine|$fixedLine").Count -eq 0)
    } catch {
        return $false
    }
}

function Invoke-BridgeVersionProbe {
    param(
        [Parameter(Mandatory = $true)][string]$ExecutablePath,
        [string]$Arguments = "--version",
        [int]$TimeoutMs = 5000
    )

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    if ($ExecutablePath -match '\.(cmd|bat)$') {
        $psi.FileName = Join-Path $env:SystemRoot "System32\cmd.exe"
        $psi.Arguments = "/d /c `"`"$ExecutablePath`" $Arguments`""
    } else {
        $psi.FileName = $ExecutablePath
        $psi.Arguments = $Arguments
    }
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    try {
        [void]$proc.Start()
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        if (!$proc.WaitForExit($TimeoutMs)) {
            try { $proc.Kill() } catch {}
            try { [void]$proc.WaitForExit(1000) } catch {}
            return @{
                TimedOut = $true
                ExitCode = -1
                FirstLine = ""
                Stdout = ""
            }
        }
        $stdoutText = if ($stdoutTask.Wait(1000)) { $stdoutTask.Result } else { "" }
        $firstLine = ""
        if ($stdoutText) {
            foreach ($line in ($stdoutText -split "`r?`n")) {
                if ($line.Trim()) {
                    $firstLine = $line.Trim()
                    break
                }
            }
        }
        return @{
            TimedOut = $false
            ExitCode = $proc.ExitCode
            FirstLine = $firstLine
            Stdout = $stdoutText
        }
    } finally {
        $proc.Dispose()
    }
}

function Remove-StaleShimLauncherWithRetry {
    param(
        [Parameter(Mandatory = $true)][string]$Path
    )

    for ($attempt = 1; $attempt -le 5; $attempt++) {
        try {
            Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
            return $true
        } catch {
            if ($attempt -eq 5) {
                Write-Warning (
                    "Unable to remove stale tg launcher shadowing managed shim after retry: " +
                    "$Path. Error: $_"
                )
                return $false
            }
            Start-Sleep -Milliseconds 250
        }
    }
    return $false
}

function Remove-StalePathLauncher {
    param([string[]]$effectivePathParts, [string[]]$ownDirs)

    # No launcher found here is run or deleted. A pip-installed tensor-grep is uninstalled through pip;
    # any other tg is only reported.
    foreach ($pathPart in $effectivePathParts) {
        foreach ($launcherName in @("tg.com", "tg.exe", "tg.bat", "tg.cmd", "tg.ps1", "tg")) {
            $candidatePath = "$pathPart\$launcherName"
            try {
                if (!(Test-Path -LiteralPath $candidatePath -PathType Leaf -ErrorAction Stop)) {
                    continue
                }
            } catch {
                Write-Verbose "Skipping inaccessible PATH entry while checking tg launchers: $candidatePath"
                continue
            }
            # One of our own folders by another route, such as a junction, holds the same files.
            $isOurs = $false
            try {
                $hash = (Get-FileHash -LiteralPath $candidatePath -ErrorAction Stop).Hash
                $isOurs = @($ownDirs | Where-Object { Test-Path -LiteralPath "$_\$launcherName" -PathType Leaf } |
                    Where-Object { (Get-FileHash -LiteralPath "$_\$launcherName" -ErrorAction SilentlyContinue).Hash -eq $hash }).Count -gt 0
            } catch {
                Write-Verbose "Could not compare $candidatePath with this installation: $_"
            }
            if ($isOurs) {
                continue
            }
            if (!(Remove-StalePythonPackageLauncher -candidatePath $candidatePath)) {
                Write-Warning (
                    "$candidatePath was left untouched: it is not part of this installation. If it runs instead " +
                    "of the new tg, rename or delete it, or move its directory later on PATH."
                )
            }
        }
    }
}

function Update-TgProfile {
    param([string]$Path, [string]$Line, [string]$Frontdoor)

    Set-StrictMode -Off
    $temp = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    $exists = $false
    $copy = ""
    try {
        [byte[]]$bytes = @()
        $exists = Test-Path -LiteralPath $Path
        if ($exists) { $bytes = [System.IO.File]::ReadAllBytes($Path) }
        # A decoding that writes every byte back: the UTF-16 BOM's, else strict UTF-8, else one char per byte.
        $head = "$($bytes[0..2])"
        $encoding = New-Object System.Text.UTF8Encoding($false, $true)
        if ($head -match '^(255 254|254 255)') {
            $encoding = New-Object System.Text.UnicodeEncoding(($head -match '^254'), $false, $true)
        }
        try {
            $text = $encoding.GetString($bytes)
        } catch {
            if ($head -match '^(255 254|254 255|239 187 191)') { throw }
            $encoding = [System.Text.Encoding]::GetEncoding(28591)
            $text = $encoding.GetString($bytes)
        }
        if ($text.Contains([string][char]0)) { throw "it looks like UTF-16 without a byte order mark" }
        $body = $text.TrimStart([char]0xFEFF)
        $tokens = $errors = $null
        $ast = [System.Management.Automation.Language.Parser]::ParseInput($body, [ref]$tokens, [ref]$errors)
        if ($errors) {
            # Windows PowerShell cannot parse some PowerShell 7 profiles.
            if (($body -split '\r?\n') -ccontains $Line) { return }
            if ($body -match '\btg\b') { throw "this PowerShell cannot parse it, and it mentions tg" }
        }
        # Only these whole statements outside a function, as some installer version wrote them, are ours.
        $ownShape = '^(function tg \{ & "[^"]*\\\.tensor-grep\\bin\\tg\.ps1" @args \}|Set-Alias -Name tg -Value "[^"]*\\\.tensor-grep\\(\.venv\\Scripts\\tg\.exe|bin\\tg\.cmd)"( -Scope Global)?)$'
        $ours = @()
        $theirs = @()
        foreach ($node in $ast.FindAll({ $true }, $true)) {
            $name = $command = ""
            $statement = $node
            if ($node -is [System.Management.Automation.Language.FunctionDefinitionAst]) {
                $name = $node.Name
            } elseif ($node -is [System.Management.Automation.Language.AssignmentStatementAst]) {
                if ($node.Left.Extent.Text -match '^\$\{?((function|alias):[\w:]+)\}?$') { $name = $Matches[1] }
            } elseif ($node -is [System.Management.Automation.Language.CommandAst]) {
                $command = [string]$node.GetCommandName()
                if ($command -match '^(Set-Alias|New-Alias|sal|nal|Set-Item|New-Item|si|ni)$') {
                    $bound = [System.Management.Automation.Language.StaticParameterBinder]::BindCommand($node).BoundParameters
                    $name = "$($bound['Name'].ConstantValue)$($bound['Path'].ConstantValue)"
                    # New-Item tg makes a file, not a command.
                    if ($command -match 'i(tem)?$' -and $name -notmatch '^(function|alias):') { $name = "" }
                    $statement = $node.Parent
                }
            }
            if ($name -notmatch '^((function|alias):\\?)?((global|script|local|private):)?tg$') { continue }
            $outer = $statement.Parent
            while ($outer -and $outer -isnot [System.Management.Automation.Language.FunctionDefinitionAst]) { $outer = $outer.Parent }
            if (!$outer -and $statement.Extent.Text -match $ownShape) {
                $ours += $statement.Extent
            } else {
                $isAlias = $command -match '^(Set-Alias|New-Alias|sal|nal)$' -or $name -like 'alias:*'
                $theirs += [PSCustomObject]@{ IsAlias = $isAlias; Start = $node.Extent.StartOffset }
            }
        }
        # An alias beats our function wherever it is; a function wins if it comes after ours.
        $lastOurs = -1
        foreach ($extent in $ours) { $lastOurs = [Math]::Max($lastOurs, $extent.StartOffset) }
        if ($theirs | Where-Object { $_.IsAlias -or $_.Start -gt $lastOurs }) {
            Write-Warning "Your own tg definition in $Path was left as it is and runs instead of the new tg. Remove it from that file to use the new tg, or run $Frontdoor directly."
        }
        $updated = $body
        foreach ($extent in ($ours | Sort-Object -Property StartOffset -Descending)) {
            $updated = $updated.Remove($extent.StartOffset, $extent.Text.Length).Insert($extent.StartOffset, $Line)
        }
        if (!$ours -and !$theirs) {
            $eol = if ($body.Contains("`n") -and !$body.Contains("`r`n")) { "`n" } else { "`r`n" }
            $updated += "$eol# Tensor-Grep Function$eol$Line$eol"
        }
        if ($updated -ceq $body) { return }
        if ($body -match '(?m)^# SIG # Begin signature block') { throw "it is signed, and a change would break the signature" }
        if (!$errors) {
            [void][System.Management.Automation.Language.Parser]::ParseInput($updated, [ref]$tokens, [ref]$errors)
            if ($errors) { throw "it would no longer load with the tg line added" }
        }
        # Swapping a symlink or hard link would leave a plain file in its place.
        if ($exists -and (Get-Item -LiteralPath $Path -Force).LinkType) { throw "it is a link to another file" }
        if (!$exists) { New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null }
        [System.IO.File]::WriteAllBytes($temp, $encoding.GetBytes($text.Substring(0, $text.Length - $body.Length) + $updated))
        # One step, so a crash never leaves a cut profile. Replace keeps the file's ACL and attributes.
        if ($exists) {
            [System.IO.File]::Replace($temp, $Path, [NullString]::Value)
        } else {
            [System.IO.File]::Move($temp, $Path)
        }
        Write-Host "Set the tg function in profile: $Path"
    } catch {
        $state = "was left unchanged ($($_.Exception.Message))"
        # A swap that failed halfway can take the profile away: the temporary file then holds all of it.
        if ($exists -and [System.IO.File]::Exists($temp) -and ![System.IO.File]::Exists($Path)) {
            try {
                [System.IO.File]::Move($temp, $Path)
                return
            } catch {
                $copy = $temp
                $state = "could not be put back ($($_.Exception.Message)). Its whole content is in ${copy}: rename that file"
            }
        }
        Write-Warning "$Path $state. If tg does not run the new install, run $Frontdoor directly."
    } finally {
        if (!$copy) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
    }
}

function Clear-TensorGrepUvCache {
    param(
        [Parameter(Mandatory = $true)][string]$uvPath,
        [Parameter(Mandatory = $true)][string]$installChannel
    )

    if ($installChannel -ne "stable") {
        return
    }
    Write-Host "      Clearing cached tensor-grep package metadata for stable install..."
    try {
        & $uvPath cache clean tensor-grep | Out-Host
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Unable to clear cached tensor-grep package metadata; continuing with fresh install attempt. Exit code: $LASTEXITCODE"
        }
    } catch {
        Write-Warning "Unable to clear cached tensor-grep package metadata; continuing with fresh install attempt. Error: $_"
    }
}

function Restore-PreviousManagedInstall {
    param([Parameter(Mandatory = $true)][string]$installDir, [Parameter(Mandatory = $true)][string]$backupInstallDir, [switch]$PreserveUnbacked, [switch]$RequireMarker)
    $managedSubdirs = @(".venv", "bin")
    $backupItem = Get-Item -LiteralPath $backupInstallDir -Force -ErrorAction SilentlyContinue
    if ($null -eq $backupItem) {
        if ($RequireMarker) { throw "Refusing rollback because expected backup directory disappeared: $backupInstallDir" }
        return
    }
    if (-not $backupItem.PSIsContainer -or (($backupItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw "Refusing rollback because backup path is not a directory: $backupInstallDir" }
    $markerPath = Join-Path $backupInstallDir ".tg-activation-in-progress"
    $preserve = [bool]$PreserveUnbacked
    $origCwd = [Environment]::CurrentDirectory
    try {
        [Environment]::CurrentDirectory = $backupInstallDir
        $pinned = Get-Item -LiteralPath $backupInstallDir -Force -ErrorAction Stop
        if (-not $pinned.PSIsContainer -or (($pinned.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or ([IO.Path]::GetFullPath($pinned.FullName).TrimEnd('\') -ne [Environment]::CurrentDirectory.TrimEnd('\'))) { throw "Refusing rollback because backup directory identity changed: $backupInstallDir" }
        $markerItem = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
        if ($null -ne $markerItem) {
            if ($markerItem.PSIsContainer -or (($markerItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or $markerItem.LinkType) { throw "Refusing rollback because activation marker is not a regular file: $markerPath" }
            $rawPhase = Get-Content -LiteralPath $markerPath -Raw -ErrorAction Stop
            if ($null -eq $rawPhase -or $rawPhase.Trim() -ne "promote") { $preserve = $true }
        } elseif ($RequireMarker) {
            throw "Refusing rollback because expected activation marker disappeared: $markerPath"
        }
        if (!(Test-Path -LiteralPath $installDir)) { New-Item -ItemType Directory -Path $installDir -Force -ErrorAction Stop | Out-Null }
        if (-not $preserve) {
            foreach ($sub in $managedSubdirs) {
                $targetSub = Join-Path $installDir $sub
                if (Test-Path -LiteralPath $targetSub) { Remove-Item -LiteralPath $targetSub -Recurse -Force -ErrorAction Stop }
                if (Test-Path -LiteralPath $targetSub) { throw "Failed to remove unbacked $targetSub during rollback" }
            }
            $mi = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
            if ($null -ne $mi -and ($mi.PSIsContainer -or (($mi.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or $mi.LinkType)) { throw "Refusing rollback because activation marker is not a regular file: $markerPath" }
            $tmpM = Join-Path $backupInstallDir (".tg-marker-" + [guid]::NewGuid().ToString("N"))
            $fs = [IO.FileStream]::new($tmpM, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
            try { $b = [Text.Encoding]::UTF8.GetBytes("rollback"); $fs.Write($b, 0, $b.Length) } finally { $fs.Dispose() }
            try {
                if ($null -ne (Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue)) { [IO.File]::Replace($tmpM, $markerPath, [NullString]::Value) }
                else { [IO.File]::Move($tmpM, $markerPath) }
            } catch { Remove-Item -LiteralPath $tmpM -Force -ErrorAction SilentlyContinue; throw }
            $script:activationPromotionStarted = $false
        }
        foreach ($sub in $managedSubdirs) {
            $targetSub = Join-Path $installDir $sub; $backupSub = Join-Path $backupInstallDir $sub
            if (Test-Path -LiteralPath $backupSub) {
                if (Test-Path -LiteralPath $targetSub) { Remove-Item -LiteralPath $targetSub -Recurse -Force -ErrorAction Stop }
                if (Test-Path -LiteralPath $targetSub) { throw "Failed to remove $targetSub before restoring previous install" }
                Move-Item -LiteralPath $backupSub -Destination $targetSub -Force -ErrorAction Stop
            }
        }
        # The replaced selection came back inside bin. One published since then is newer and stays.
        $selectionPath = Join-Path $installDir "runtime-selection.json"
        $keptSelection = Join-Path $installDir "bin\.tg-previous-runtime-selection.json"
        if ($null -ne (Get-Item -LiteralPath $keptSelection -Force -ErrorAction SilentlyContinue)) {
            if ($null -eq (Get-Item -LiteralPath $selectionPath -Force -ErrorAction SilentlyContinue)) { [IO.File]::Move($keptSelection, $selectionPath) }
            else { Remove-Item -LiteralPath $keptSelection -Force -ErrorAction Stop }
        }
        $mi = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
        if ($null -ne $mi) {
            if ($mi.PSIsContainer -or (($mi.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or $mi.LinkType) { throw "Refusing rollback cleanup because activation marker is not a regular file: $markerPath" }
            Remove-Item -LiteralPath $markerPath -Force -ErrorAction Stop
        }
    } finally { [Environment]::CurrentDirectory = $origCwd }
    $remaining = @(Get-ChildItem -LiteralPath $backupInstallDir -Force -ErrorAction Stop)
    if ($remaining.Count -gt 0) { throw "Refusing recursive cleanup of non-empty backup directory '$backupInstallDir' (remaining: $($remaining[0].Name))" }
    [System.IO.Directory]::Delete($backupInstallDir, $false)
    if (Test-Path -LiteralPath $backupInstallDir) { throw "Failed to remove backup directory after rollback: $backupInstallDir" }
}

function Recover-IncompleteManagedActivation {
    param([Parameter(Mandatory = $true)][string]$installDir, [Parameter(Mandatory = $true)][string]$backupInstallDir)
    $backupItem = Get-Item -LiteralPath $backupInstallDir -Force -ErrorAction SilentlyContinue
    if ($null -eq $backupItem) { return }
    if (-not $backupItem.PSIsContainer -or (($backupItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw "Refusing recovery because backup path is not a directory: $backupInstallDir" }
    $managedSubdirs = @(".venv", "bin"); $activationMarkerName = ".tg-activation-in-progress"
    $markerPath = Join-Path $backupInstallDir $activationMarkerName
    $hasMarker = $false
    $origCwd = [Environment]::CurrentDirectory
    try {
        [Environment]::CurrentDirectory = $backupInstallDir
        $pinned = Get-Item -LiteralPath $backupInstallDir -Force -ErrorAction Stop
        if (-not $pinned.PSIsContainer -or (($pinned.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or ([IO.Path]::GetFullPath($pinned.FullName).TrimEnd('\') -ne [Environment]::CurrentDirectory.TrimEnd('\'))) { throw "Refusing recovery because backup directory identity changed: $backupInstallDir" }
        foreach ($tmp in @(Get-ChildItem -LiteralPath $backupInstallDir -Force | Where-Object { $_.Name -like ".tg-marker-*" -and -not $_.PSIsContainer })) { Remove-Item -LiteralPath $tmp.FullName -Force -ErrorAction Stop }
        $markerItem = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
        if ($null -ne $markerItem) {
            if ($markerItem.PSIsContainer -or (($markerItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or $markerItem.LinkType) { throw "Refusing recovery because activation marker is not a regular file: $markerPath" }
            $hasMarker = $true
        }
    } finally { [Environment]::CurrentDirectory = $origCwd }
    if ($hasMarker) {
        Restore-PreviousManagedInstall -installDir $installDir -backupInstallDir $backupInstallDir -RequireMarker
        return
    }
    $claimParent = "$backupInstallDir.claim." + [guid]::NewGuid().ToString("N")
    New-Item -ItemType Directory -Path $claimParent -ErrorAction Stop | Out-Null
    $claimedBackup = Join-Path $claimParent "backup"
    try {
        [IO.Directory]::Move($backupInstallDir, $claimedBackup)
        $ci = Get-Item -LiteralPath $claimedBackup -Force -ErrorAction Stop
        if (-not $ci.PSIsContainer -or (($ci.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw "Refusing recovery because claimed backup path is not a directory: $backupInstallDir" }
        if ($null -ne (Get-Item -LiteralPath (Join-Path $claimedBackup $activationMarkerName) -Force -ErrorAction SilentlyContinue)) { throw "Refusing markerless recovery because activation marker appeared during claim: $backupInstallDir" }
        $hasManaged = $false
        foreach ($sub in $managedSubdirs) { if (Test-Path -LiteralPath (Join-Path $claimedBackup $sub)) { $hasManaged = $true; break } }
        if (-not $hasManaged) { [IO.Directory]::Move($claimedBackup, $backupInstallDir); return }
        if (!(Test-Path -LiteralPath $installDir)) { New-Item -ItemType Directory -Path $installDir -Force -ErrorAction Stop | Out-Null }
        $hasRemaining = $false
        foreach ($entry in @(Get-ChildItem -LiteralPath $claimedBackup -Force -ErrorAction Stop)) {
            if ($entry.Name -in $managedSubdirs) { continue }
            $destPath = Join-Path $installDir $entry.Name
            if (!(Test-Path -LiteralPath $destPath)) { Move-Item -LiteralPath $entry.FullName -Destination $destPath -ErrorAction Stop }
            else { $hasRemaining = $true }
        }
        foreach ($sub in $managedSubdirs) {
            $backupSub = Join-Path $claimedBackup $sub; $targetSub = Join-Path $installDir $sub
            if (Test-Path -LiteralPath $backupSub) {
                if (!(Test-Path -LiteralPath $targetSub)) { Move-Item -LiteralPath $backupSub -Destination $targetSub -Force -ErrorAction Stop }
                elseif (-not $hasRemaining) {
                    $si = Get-Item -LiteralPath $backupSub -Force -ErrorAction Stop
                    if (($si.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw "Refusing recursive cleanup of symlinked managed subdir '$backupSub'" }
                    Remove-Item -LiteralPath $backupSub -Recurse -Force -ErrorAction Stop
                }
            }
        }
        $remaining = @(Get-ChildItem -LiteralPath $claimedBackup -Force -ErrorAction Stop)
        if ($remaining.Count -gt 0) { throw "Refusing recursive cleanup of backup directory '$backupInstallDir' because remaining entries exist (e.g. $($remaining[0].Name))" }
        [System.IO.Directory]::Delete($claimedBackup, $false)
    } catch {
        if ((Test-Path -LiteralPath $claimedBackup) -and -not (Test-Path -LiteralPath $backupInstallDir)) { try { [IO.Directory]::Move($claimedBackup, $backupInstallDir) } catch {} }
        throw
    } finally { if (Test-Path -LiteralPath $claimParent) { try { [System.IO.Directory]::Delete($claimParent, $false) } catch {} } }
    if ((Test-Path -LiteralPath $claimedBackup) -or (Test-Path -LiteralPath $backupInstallDir)) { throw "Failed to remove recovered backup directory: $backupInstallDir" }
}

function Commit-StagedManagedInstall {
    param([Parameter(Mandatory = $true)][string]$installDir, [Parameter(Mandatory = $true)][string]$stagingInstallDir, [Parameter(Mandatory = $true)][string]$backupInstallDir)
    $managedSubdirs = @(".venv", "bin"); $activationMarkerName = ".tg-activation-in-progress"
    $writeMarker = {
        param([string]$dir, [string]$path, [string]$val)
        $tmpM = Join-Path $dir (".tg-marker-" + [guid]::NewGuid().ToString("N"))
        $fs = [IO.FileStream]::new($tmpM, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $b = [Text.Encoding]::UTF8.GetBytes($val); $fs.Write($b, 0, $b.Length) } finally { $fs.Dispose() }
        try {
            if ($null -ne (Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue)) { [IO.File]::Replace($tmpM, $path, [NullString]::Value) }
            else { [IO.File]::Move($tmpM, $path) }
        } catch { Remove-Item -LiteralPath $tmpM -Force -ErrorAction SilentlyContinue; throw }
    }
    Recover-IncompleteManagedActivation -installDir $installDir -backupInstallDir $backupInstallDir
    $backupItem = Get-Item -LiteralPath $backupInstallDir -Force -ErrorAction SilentlyContinue
    if ($null -ne $backupItem) {
        if (-not $backupItem.PSIsContainer -or (($backupItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw "Refusing activation because backup path is not a directory: $backupInstallDir" }
        $remaining = @(Get-ChildItem -LiteralPath $backupInstallDir -Force -ErrorAction Stop)
        if ($remaining.Count -gt 0) { throw "Refusing recursive cleanup of non-empty backup directory '$backupInstallDir' (remaining: $($remaining[0].Name))" }
        [System.IO.Directory]::Delete($backupInstallDir, $false)
    }
    if (Test-Path -LiteralPath $backupInstallDir) { throw "Refusing to activate staged install because previous backup directory could not be removed: $backupInstallDir" }
    # `tg update` names its runtime here, so this install takes effect only without it.
    $selectionPath = Join-Path $installDir "runtime-selection.json"
    if (Test-Path -LiteralPath $selectionPath -PathType Container) { throw "Refusing activation because the runtime selection is a folder, not a file: $selectionPath" }
    if (!(Test-Path -LiteralPath $installDir)) { New-Item -ItemType Directory -Path $installDir -Force -ErrorAction Stop | Out-Null }
    $staleSelection = Join-Path $installDir "bin\.tg-previous-runtime-selection.json"
    if ($null -ne (Get-Item -LiteralPath $staleSelection -Force -ErrorAction SilentlyContinue)) { Remove-Item -LiteralPath $staleSelection -Force -ErrorAction Stop }
    $bakParent = Split-Path -Parent $backupInstallDir
    if ($bakParent -and !(Test-Path -LiteralPath $bakParent)) { New-Item -ItemType Directory -Path $bakParent -Force -ErrorAction Stop | Out-Null }
    New-Item -ItemType Directory -Path $backupInstallDir -ErrorAction Stop | Out-Null
    $markerPath = Join-Path $backupInstallDir $activationMarkerName
    $origCwd = [Environment]::CurrentDirectory
    $script:activationInstallDir = $installDir; $script:activationBackupDir = $backupInstallDir
    $script:activationInProgress = $false; $script:activationPromotionStarted = $false; $script:activationCommitted = $false
    try {
        [Environment]::CurrentDirectory = $backupInstallDir
        $pinned = Get-Item -LiteralPath $backupInstallDir -Force -ErrorAction Stop
        if (-not $pinned.PSIsContainer -or (($pinned.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or ([IO.Path]::GetFullPath($pinned.FullName).TrimEnd('\') -ne [Environment]::CurrentDirectory.TrimEnd('\'))) { throw "Refusing activation because backup directory identity changed: $backupInstallDir" }
        $mi = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
        if ($null -ne $mi) { throw "Refusing activation because activation marker already exists: $markerPath" }
        & $writeMarker $backupInstallDir $markerPath "backup"
        $script:activationInProgress = $true
        foreach ($sub in $managedSubdirs) {
            $currentSub = Join-Path $installDir $sub; $backupSub = Join-Path $backupInstallDir $sub
            if (Test-Path -LiteralPath $currentSub) { Move-Item -LiteralPath $currentSub -Destination $backupSub -ErrorAction Stop }
        }
        # A rename, never a copy: it moves a link itself and fails if the file is held.
        if ($null -ne (Get-Item -LiteralPath $selectionPath -Force -ErrorAction SilentlyContinue)) {
            # Inside bin: published installers refuse a backup folder with any other entry.
            $keptDir = Join-Path $backupInstallDir "bin"
            [void][IO.Directory]::CreateDirectory($keptDir)
            [IO.File]::Move($selectionPath, (Join-Path $keptDir ".tg-previous-runtime-selection.json"))
        }
        $mi = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
        if ($null -eq $mi -or $mi.PSIsContainer -or (($mi.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or $mi.LinkType) { throw "Refusing promotion because activation marker is not a regular file: $markerPath" }
        & $writeMarker $backupInstallDir $markerPath "promote"
        $script:activationPromotionStarted = $true
        foreach ($sub in $managedSubdirs) {
            $stagedSub = Join-Path $stagingInstallDir $sub; $targetSub = Join-Path $installDir $sub
            # Move-Item would put the folder inside one that something else has created meanwhile.
            if (Test-Path -LiteralPath $targetSub) { throw "Refusing promotion because it was created during activation: $targetSub" }
            if (Test-Path -LiteralPath $stagedSub) { Move-Item -LiteralPath $stagedSub -Destination $targetSub -ErrorAction Stop }
        }
        $mi = Get-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
        if ($null -eq $mi -or $mi.PSIsContainer -or (($mi.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or $mi.LinkType) { throw "Refusing commit because activation marker is not a regular file: $markerPath" }
        Remove-Item -LiteralPath $markerPath -Force -ErrorAction Stop
        $script:activationCommitted = $true; $script:activationInProgress = $false; $script:activationPromotionStarted = $false
    } finally {
        [Environment]::CurrentDirectory = $origCwd
        if ($script:activationInProgress -and -not $script:activationCommitted) {
            $preserveUnbacked = -not $script:activationPromotionStarted
            try { Restore-PreviousManagedInstall -installDir $installDir -backupInstallDir $backupInstallDir -PreserveUnbacked:$preserveUnbacked }
            finally { $script:activationInProgress = $false; $script:activationPromotionStarted = $false }
        }
    }
    $postBak = Get-Item -LiteralPath $backupInstallDir -Force -ErrorAction SilentlyContinue
    if ($null -ne $postBak) {
        if (-not $postBak.PSIsContainer -or (($postBak.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw "Installation committed to $installDir, but backup path is not a directory: $backupInstallDir" }
        $claimParent = "$backupInstallDir.claim." + [guid]::NewGuid().ToString("N")
        New-Item -ItemType Directory -Path $claimParent -ErrorAction Stop | Out-Null
        $claimedBackup = Join-Path $claimParent "backup"
        try {
            [IO.Directory]::Move($backupInstallDir, $claimedBackup)
            $ci = Get-Item -LiteralPath $claimedBackup -Force -ErrorAction Stop
            if (-not $ci.PSIsContainer -or (($ci.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw "Installation committed to $installDir, but claimed backup path is not a directory: $backupInstallDir" }
            foreach ($sub in $managedSubdirs) {
                $backupSub = Join-Path $claimedBackup $sub
                if (Test-Path -LiteralPath $backupSub) {
                    $si = Get-Item -LiteralPath $backupSub -Force -ErrorAction Stop
                    if (($si.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw "Installation committed to $installDir, but refusing recursive cleanup of symlinked '$backupSub'" }
                    Remove-Item -LiteralPath $backupSub -Recurse -Force -ErrorAction Stop
                }
            }
            $remaining = @(Get-ChildItem -LiteralPath $claimedBackup -Force -ErrorAction Stop)
            if ($remaining.Count -gt 0) { throw "Installation committed to $installDir, but refusing recursive cleanup of non-empty backup directory '$backupInstallDir' (remaining: $($remaining[0].Name))" }
            [System.IO.Directory]::Delete($claimedBackup, $false)
        } catch {
            if ((Test-Path -LiteralPath $claimedBackup) -and -not (Test-Path -LiteralPath $backupInstallDir)) { try { [IO.Directory]::Move($claimedBackup, $backupInstallDir) } catch {} }
            throw
        } finally { if (Test-Path -LiteralPath $claimParent) { try { [System.IO.Directory]::Delete($claimParent, $false) } catch {} } }
    }
    if (Test-Path -LiteralPath $backupInstallDir) { throw "Installation committed to $installDir, but failed to remove backup directory: $backupInstallDir" }
    if (Test-Path -LiteralPath $stagingInstallDir) { Remove-Item -LiteralPath $stagingInstallDir -Recurse -Force -ErrorAction Stop }
}

Write-Host "=========================================================="
Write-Host "           TENSOR-GREP WINDOWS INSTALLER                  "
Write-Host "=========================================================="

$uvExtractDir = $null
$uvTempDir = $null
$script:activationInProgress = $false
$script:activationPromotionStarted = $false
$script:activationCommitted = $false
$script:activationInstallDir = $null
$script:activationBackupDir = $null
$activationMarkerName = ".tg-activation-in-progress"

try {
    # 1. Download and verify uv
    # Pin uv to an exact version and verify its SHA-256 before execution. We download the release
    # zip directly from GitHub and check it against a committed checksum table
    # (scripts/uv_checksums.json) instead of running the astral.sh remote installer, which lacks
    # binary checksum verification on Windows (see https://github.com/astral-sh/uv/issues/13074).
    # Bump both $uvVersion and the committed checksums together when upgrading.
    $uvVersion = "0.13.4"
    # SHA-256 of uv-<triple>-pc-windows-msvc.zip — source of truth: scripts/uv_checksums.json.
    $uvKnownSha256 = @{
        "x86_64"  = "ccec7508a07d9933d7cb1261880633efcf1f30d6e6eddab21823f1dae6f23225"
        "aarch64" = "c4bc5a9534b2bb6a12fe29ea748445e1a6f9cb7bb275211c4fb74c52ecf317a5"
    }
    Write-Host "[1/4] Downloading uv package manager (pinned $uvVersion)..."
    # Detect CPU architecture to pick the correct release artifact.
    $osArch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
    $uvArch = switch ($osArch) {
        "Arm64" { "aarch64" }
        default { "x86_64" }
    }
    $uvTriple = "uv-$uvArch-pc-windows-msvc"
    $uvZipName = "$uvTriple.zip"
    $uvZipUrl = "https://github.com/astral-sh/uv/releases/download/$uvVersion/$uvZipName"
    $uvExpectedSha = $uvKnownSha256[$uvArch]
    if (!$uvExpectedSha) {
        throw "No committed SHA-256 for uv arch '$uvArch' (version $uvVersion). Update scripts/uv_checksums.json and the embedded table in install.ps1."
    }
    $uvTempPath = Join-Path $env:TEMP ("tensor-grep-uv-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $uvTempPath -ErrorAction Stop | Out-Null
    $uvTempDir = $uvTempPath
    $uvZipPath = Join-Path $uvTempDir $uvZipName
    $uvExtractDir = Join-Path $uvTempDir "extract"
    try {
        Invoke-HttpsDownload -Url $uvZipUrl -OutFile $uvZipPath
        $actualSha = (Get-FileHash -LiteralPath $uvZipPath -Algorithm SHA256).Hash.ToLower()
        if ($actualSha -ne $uvExpectedSha) {
            throw "uv zip checksum MISMATCH for $uvZipName (expected $uvExpectedSha, got $actualSha). Aborting installation."
        }
        Write-Host "      uv zip checksum verified OK ($uvZipName)."
        Expand-Archive -LiteralPath $uvZipPath -DestinationPath $uvExtractDir -Force
    } finally {
        Remove-Item -LiteralPath $uvZipPath -Force -ErrorAction SilentlyContinue
    }
    # Run this exact binary from the checksum-verified archive, never a PATH-resolved uv.
    $uvExePath = Join-Path $uvExtractDir "$uvTriple\uv.exe"
    if (!(Test-Path -LiteralPath $uvExePath)) {
        $uvExePath = Get-ChildItem -LiteralPath $uvExtractDir -Filter "uv.exe" -Recurse `
            -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
    }
    if (!$uvExePath -or !(Test-Path -LiteralPath $uvExePath)) {
        throw "uv.exe not found in extracted zip at $uvExtractDir."
    }
    $uvPath = $uvExePath

    # 2. Detect GPU Configuration
    Write-Host "[2/4] Detecting hardware for optimal routing..."
    $gpuNames = @()
    try {
        $gpuQuery = @(Get-CimInstance -ClassName Win32_VideoController -ErrorAction Stop)
        $gpuNames = @($gpuQuery | ForEach-Object { $_.Name } | Where-Object { $_ })
    } catch {
        $gpuNames = @()
    }
    $gpuNamesText = $gpuNames -join "`n"
    $hardwareFlag = "cpu"
    $indexUrl = ""

    if ($gpuNamesText -match "NVIDIA") {
        Write-Host "      Detected NVIDIA GPU. Configuring for CUDA 12.8."
        $hardwareFlag = "nvidia"
        $indexArg = "--index-url"
        $indexUrl = "https://download.pytorch.org/whl/cu128"
    } elseif ($gpuNamesText -match "AMD|Radeon") {
        Write-Host "      Detected AMD GPU. Windows ROCm support is selected/experimental; configuring CPU fallback."
    } else {
        Write-Host "      No compatible GPU detected. Configuring for CPU-only execution."
    }

    # 3. Create Isolated Environment
    $installDir = "$env:USERPROFILE\.tensor-grep"
    $stagingInstallDir = "$installDir.installing"
    $backupInstallDir = "$installDir.previous"
    Remove-Item -LiteralPath $stagingInstallDir -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $stagingInstallDir | Out-Null

    Write-Host "[3/4] Building isolated Python 3.12 environment..."
    Clear-TensorGrepUvCache -uvPath $uvPath -installChannel $installChannel
    Set-Location $stagingInstallDir
    Invoke-CheckedNativeCommand -Description "Create managed Python environment" -Command {
        & $uvPath venv --python 3.12 .venv
    }

    # 4. Install PyTorch bindings and the tool
    Write-Host "[4/4] Installing tensor-grep and ML bindings (this may take a few minutes for CUDA)..."
    $tagVersion = if ($requestedVersion) { $requestedVersion } else { $pinnedReleaseVersion }
    $pkgSpec = if ($installChannel -eq "tag") {
        "git+https://github.com/oimiragieo/tensor-grep.git@v$tagVersion"
    } elseif ($requestedVersion) {
        "tensor-grep==$requestedVersion"
    } else {
        "tensor-grep"
    }
    Write-Host "      Install source: $installChannel"
    if ($installChannel -eq "stable") {
        Write-Host "      Package: $pkgSpec"
    }

    if ($hardwareFlag -ne "cpu") {
        # Install PyTorch with specific index first to ensure correct wheel resolution
        Invoke-CheckedNativeCommand -Description "Install PyTorch bindings" -Command {
            & $uvPath pip install torch torchvision torchaudio $indexArg $indexUrl --python "$stagingInstallDir\.venv\Scripts\python.exe"
        }
        $pkgRequirement = if ($installChannel -eq "tag") {
            "tensor-grep[gpu-win,nlp,ast] @ $pkgSpec"
        } elseif ($requestedVersion) {
            "tensor-grep[gpu-win,nlp,ast]==$requestedVersion"
        } else {
            "tensor-grep[gpu-win,nlp,ast]"
        }
        Invoke-CheckedNativeCommand -Description "Install tensor-grep package" -Command {
            & $uvPath pip install $pkgRequirement --python "$stagingInstallDir\.venv\Scripts\python.exe"
        }
    } else {
        $pkgRequirement = if ($installChannel -eq "tag") {
            "tensor-grep[ast,nlp] @ $pkgSpec"
        } elseif ($requestedVersion) {
            "tensor-grep[ast,nlp]==$requestedVersion"
        } else {
            "tensor-grep[ast,nlp]"
        }
        Invoke-CheckedNativeCommand -Description "Install tensor-grep package" -Command {
            & $uvPath pip install $pkgRequirement --python "$stagingInstallDir\.venv\Scripts\python.exe"
        }
    }

    # Ensure AST runtime grammars are present explicitly across environments.
    Invoke-CheckedNativeCommand -Description "Install AST runtime grammars" -Command {
        & $uvPath pip install tree-sitter tree-sitter-python tree-sitter-javascript --python "$stagingInstallDir\.venv\Scripts\python.exe"
    }

    # 5. Prepare the front-door wrapper inside the staged install before replacing
    # the existing managed directory. A failed native download or interrupted shim
    # write must not leave public shims pointing at a half-built install.
    $frontdoorDir = Join-Path $installDir "bin"
    $stagingFrontdoorDir = Join-Path $stagingInstallDir "bin"
    if (!(Test-Path $stagingFrontdoorDir)) {
        New-Item -ItemType Directory -Path $stagingFrontdoorDir -Force | Out-Null
    }
    $installedVersion = (& "$stagingInstallDir\.venv\Scripts\python.exe" -c "import importlib.metadata; print(importlib.metadata.version('tensor-grep'))").Trim()
    if ($LASTEXITCODE -ne 0 -or !$installedVersion) {
        throw "Read installed tensor-grep version failed with exit code $LASTEXITCODE"
    }
    $nativeFrontdoorPath = Join-Path $frontdoorDir "tg.exe"
    $stagingNativeFrontdoorPath = Install-NativeFrontdoorBinary `
        -frontdoorDir $stagingFrontdoorDir `
        -installedVersion $installedVersion `
        -installChannel $installChannel `
        -hardwareFlag $hardwareFlag
    $nativeFrontdoorFlavor = if ($script:TensorGrepNativeFrontdoorFlavor) {
        $script:TensorGrepNativeFrontdoorFlavor
    } else {
        "cpu"
    }
    $nativeFrontdoorRequestedFlavor = $env:TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR
    if (!$nativeFrontdoorRequestedFlavor) {
        $nativeFrontdoorRequestedFlavor = $env:TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR
    }
    $nativeFrontdoorRequestedFlavor = if ($nativeFrontdoorRequestedFlavor) {
        $nativeFrontdoorRequestedFlavor.ToLowerInvariant()
    } else {
        "cpu"
    }
    if ($nativeFrontdoorRequestedFlavor -eq "cuda") {
        $nativeFrontdoorRequestedFlavor = "nvidia"
    }
    if ($nativeFrontdoorRequestedFlavor -notin @("nvidia", "cpu")) {
        $nativeFrontdoorRequestedFlavor = "cpu"
    }
    $frontdoorCmdPath = Join-Path $frontdoorDir "tg.cmd"
    $frontdoorPs1Path = Join-Path $frontdoorDir "tg.ps1"
    $frontdoorBashPath = Join-Path $frontdoorDir "tg"
    $msysInstallDir = Convert-ToMsysPath $installDir
    $frontdoorArgBridgePath = Join-Path $frontdoorDir "tg-cmd-bridge.py"
    $wslInstallDir = Convert-ToWslPath $installDir
    $stagingFrontdoorCmdPath = Join-Path $stagingFrontdoorDir "tg.cmd"
    $stagingFrontdoorPs1Path = Join-Path $stagingFrontdoorDir "tg.ps1"
    $stagingFrontdoorBashPath = Join-Path $stagingFrontdoorDir "tg"
    $stagingFrontdoorArgBridgePath = Join-Path $stagingFrontdoorDir "tg-cmd-bridge.py"
    $stagingNativeMetadataPath = Join-Path $stagingFrontdoorDir "tg-native-metadata.json"
    if ((Test-Path -LiteralPath $stagingNativeFrontdoorPath) -and ($stagingNativeFrontdoorPath -ne (Join-Path $stagingFrontdoorDir "tg.exe"))) {
        Move-Item -LiteralPath $stagingNativeFrontdoorPath -Destination (Join-Path $stagingFrontdoorDir "tg.exe") -Force
    }
    if (Test-Path -LiteralPath (Join-Path $stagingFrontdoorDir "tg.exe")) {
        $nativeMetadata = @{
            artifact = "tensor_grep_native_frontdoor_metadata"
            version = $installedVersion
            asset_flavor = $nativeFrontdoorFlavor
            requested_asset_flavor = $nativeFrontdoorRequestedFlavor
            asset_name = $script:TensorGrepNativeFrontdoorAssetName
        } | ConvertTo-Json -Depth 3
        Write-Utf8NoBomFile -Path $stagingNativeMetadataPath -Value ($nativeMetadata + "`n")
    }
    # CMD batch %~1 expansion cannot isolate literal embedded double quotes; prefer tg.exe/tg.ps1 for such args.
    $frontdoorCmdContent = (
        "@echo off`r`n" +
        "setlocal DisableDelayedExpansion`r`n" +
        "set PYTHONUTF8=1`r`n" +
        "set PYTHONIOENCODING=utf-8`r`n" +
        'set "TG_SIDECAR_PYTHON=%~dp0..\.venv\Scripts\python.exe"' + "`r`n" +
        'set "TG_NATIVE_TG_BINARY=%~dp0tg.exe"' + "`r`n" +
        'set "TG_CMD_BRIDGE=%~dp0tg-cmd-bridge.py"' + "`r`n" +
        "set TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR=$nativeFrontdoorRequestedFlavor`r`n" +
        "set TG_NATIVE_FRONTDOOR_FLAVOR=$nativeFrontdoorFlavor`r`n" +
        "set /a TG_CMD_SHIM_ARGC=0`r`n" +
        ":tg_arg_loop`r`n" +
        'if not "%~1"=="" goto tg_arg_keep' + "`r`n" +
        "if [%1]==[] goto tg_arg_done`r`n" +
        ":tg_arg_keep`r`n" +
        "set /a TG_CMD_SHIM_ARGC+=1`r`n" +
        'set "TG_CMD_SHIM_ARG_%TG_CMD_SHIM_ARGC%=%~1"' + "`r`n" +
        "shift`r`n" +
        "goto tg_arg_loop`r`n" +
        ":tg_arg_done`r`n" +
        '"%TG_SIDECAR_PYTHON%" -I -X utf8 "%TG_CMD_BRIDGE%"' + "`r`n"
    )
    $frontdoorPs1Content = @"
`$tgInstallDir = Split-Path -Parent `$PSScriptRoot
`$tgPythonExe = Join-Path `$tgInstallDir ".venv\Scripts\python.exe"
`$tgNativeExe = Join-Path `$PSScriptRoot "tg.exe"
`$env:PYTHONUTF8 = "1"
`$env:PYTHONIOENCODING = "utf-8"
`$env:TG_SIDECAR_PYTHON = `$tgPythonExe
`$env:TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR = "$nativeFrontdoorRequestedFlavor"
`$env:TG_NATIVE_FRONTDOOR_FLAVOR = "$nativeFrontdoorFlavor"
if (Test-Path -LiteralPath `$tgNativeExe) {
    `$env:TG_NATIVE_TG_BINARY = `$tgNativeExe
    & `$tgNativeExe @args
} else {
    if (`$env:TG_NATIVE_TG_BINARY -and -not (Test-Path -LiteralPath `$env:TG_NATIVE_TG_BINARY)) {
        Remove-Item Env:TG_NATIVE_TG_BINARY
    }
    & `$tgPythonExe -I -X utf8 -m tensor_grep @args
}
exit `$LASTEXITCODE
"@
    $cmdArgvBridgeContent = @'
import os
import runpy
import subprocess
import sys

try:
    argc = int(os.environ.get("TG_CMD_SHIM_ARGC", "0") or "0")
except ValueError:
    argc = 0

argv = [
    os.environ.get(f"TG_CMD_SHIM_ARG_{index}", "")
    for index in range(1, argc + 1)
]

os.environ["PYTHONUTF8"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
native_tg = os.environ.get("TG_NATIVE_TG_BINARY")
if native_tg and os.path.isfile(native_tg):
    completed = subprocess.run([native_tg] + argv, check=False)
    raise SystemExit(completed.returncode)
# tg refuses to search when this names a missing file.
os.environ.pop("TG_NATIVE_TG_BINARY", None)
sys.argv = ["tensor-grep"] + argv
runpy.run_module("tensor_grep", run_name="__main__")
'@
    $frontdoorBashContent = @"
#!/usr/bin/env bash
if [ -f "$msysInstallDir/.venv/Scripts/python.exe" ]; then
    TG_NATIVE="$msysInstallDir/bin/tg.exe"
    TG_PYTHON="$msysInstallDir/.venv/Scripts/python.exe"
else
    TG_NATIVE="$wslInstallDir/bin/tg.exe"
    TG_PYTHON="$wslInstallDir/.venv/Scripts/python.exe"
fi
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export TG_SIDECAR_PYTHON="`$TG_PYTHON"
export TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="$nativeFrontdoorRequestedFlavor"
export TG_NATIVE_FRONTDOOR_FLAVOR="$nativeFrontdoorFlavor"
if [ -f "`$TG_NATIVE" ]; then
    export TG_NATIVE_TG_BINARY="`$TG_NATIVE"
    exec "`$TG_NATIVE" "`$@"
fi
[ -f "`$TG_NATIVE_TG_BINARY" ] || unset TG_NATIVE_TG_BINARY
exec "`$TG_PYTHON" -I -X utf8 -m tensor_grep "`$@"
"@
    Write-AsciiFile -Path $stagingFrontdoorCmdPath -Value $frontdoorCmdContent
    Write-AsciiFile -Path $stagingFrontdoorArgBridgePath -Value $cmdArgvBridgeContent
    Write-Utf8NoBomFile -Path $stagingFrontdoorPs1Path -Value $frontdoorPs1Content
    Write-BashFile -Path $stagingFrontdoorBashPath -Value $frontdoorBashContent

    Set-Location -Path $env:USERPROFILE
    Commit-StagedManagedInstall `
        -installDir $installDir `
        -stagingInstallDir $stagingInstallDir `
        -backupInstallDir $backupInstallDir
    Set-Location $installDir

    Write-Host "      Installing managed external LSP providers..."
    try {
        $lspRaw = & $frontdoorCmdPath lsp-setup --json 2>$null
        $lspExitCode = $LASTEXITCODE
        $lspPayload = $null
        try {
            $lspText = ($lspRaw | Out-String)
            if ($lspText -and $lspText.Trim()) {
                $lspPayload = ($lspText | ConvertFrom-Json)
            }
        } catch {
            $lspPayload = $null
        }
        $summary = if ($lspPayload -and ($lspPayload.PSObject.Properties.Name -contains "summary")) { $lspPayload.summary } else { $null }
        if ($lspExitCode -ne 0) {
            Write-Warning "Managed external LSP provider setup failed; run 'tg lsp-setup' manually."
        }
        if ($summary -and ($null -ne $summary.available_count) -and ($null -ne $summary.total_count)) {
            $availList = if ($summary.available_languages) { ($summary.available_languages -join ', ') } else { 'none' }
            Write-Host "      Managed external LSPs ready: $($summary.available_count)/$($summary.total_count) ($availList)."
            if ($summary.next_step_hint) {
                Write-Host "      $($summary.next_step_hint)"
            }
        } elseif ($lspExitCode -eq 0) {
            Write-Host "      Managed external LSP providers installed."
        }
    } catch {
        Write-Warning "Managed external LSP provider setup failed; run 'tg lsp-setup' manually."
    }

    $shimDirs = @(
        "$env:USERPROFILE\.local\bin",
        "$env:USERPROFILE\bin"
    )
    $managedPathDirs = @($frontdoorDir) + $shimDirs
    # Bash shims carry the front-door's own MSYS/WSL-detection + native-or-python exec logic
    # directly (identical to $frontdoorBashContent) instead of exec-chaining to the front-door
    # script. This collapses the compat-shim invocation from 2 bash-process hops to 1.
    $expectedBridgeVersion = "tg $installedVersion"
    $installedShimPaths = @()
    foreach ($shimDir in $shimDirs) {
        if (!(Test-Path $shimDir)) {
            New-Item -ItemType Directory -Path $shimDir -Force | Out-Null
        }
        # Decide ownership of every tg* name before deleting or writing anything here.
        $skipReasons = @()
        foreach ($staleShimName in @("tg.com", "tg.exe", "tg.bat", "tg.ps1", "tg", "tg.cmd")) {
            $staleShimPath = Join-Path $shimDir $staleShimName
            # The item itself, so that a link's attributes can be read.
            $staleShimItem = Get-Item -LiteralPath $staleShimPath -Force -ErrorAction SilentlyContinue
            if (!$staleShimItem) {
                continue
            }
            if ($staleShimName -eq "tg.exe") {
                $staleVersion = ""
                try {
                    $staleProbe = Invoke-BridgeVersionProbe -ExecutablePath $staleShimPath -TimeoutMs 5000
                    if ((!$staleProbe.TimedOut) -and ($staleProbe.ExitCode -eq 0)) {
                        $staleVersion = [string]$staleProbe.FirstLine
                    }
                } catch {
                    $staleVersion = ""
                }
                if ($staleShimItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                    $skipReasons += "$staleShimPath is a link, so it was not replaced."
                } elseif ($staleVersion -and !(Test-TensorGrepLauncher -CandidatePath $staleShimPath -VersionLine $staleVersion)) {
                    $skipReasons += "Skipping foreign tg.exe in tensor-grep shim dir: $staleShimPath. Python subprocess tg.exe bridge was not installed because a foreign tg.exe already exists."
                } elseif (!$staleVersion) {
                    $skipReasons += "$staleShimPath could not be verified as tensor-grep's (--version did not answer)."
                }
            } elseif (!(Test-ManagedTextShim -Path $staleShimPath)) {
                $skipReasons += "$staleShimPath was not written by this installer, or was edited since."
            }
        }
        if ($skipReasons.Count -gt 0) {
            Write-Warning (
                "Leaving $shimDir untouched: no tensor-grep shim was written there. $($skipReasons -join ' ') " +
                "To get the shims there, delete or rename it, then rerun. " +
                "The managed tg in $frontdoorDir is first on your user PATH."
            )
            continue
        }
        foreach ($staleShimName in @("tg.com", "tg.exe", "tg.bat", "tg.ps1", "tg")) {
            $staleShimPath = Join-Path $shimDir $staleShimName
            if (Test-Path -LiteralPath $staleShimPath) {
                if (Remove-StaleShimLauncherWithRetry -Path $staleShimPath) {
                    Write-Host "Removed stale tg launcher shadowing managed shim: $staleShimPath"
                }
            }
        }
        $cmdShimPath = "$shimDir\tg.cmd"
        $exeShimPath = "$shimDir\tg.exe"
        $exeShimMarkerPath = "$shimDir\tg.exe.tensor-grep-bridge"
        $ps1ShimPath = "$shimDir\tg.ps1"
        $bashShimPath = "$shimDir\tg"
        $shimRelToInstall = if ((Split-Path -Leaf (Split-Path -Parent $shimDir)) -eq ".local") { "..\..\.tensor-grep" } else { "..\.tensor-grep" }
        # CMD batch %~1 expansion cannot isolate literal embedded double quotes; prefer tg.exe/tg.ps1 for such args.
        $cmdShimContent = (
            "@echo off`r`n" +
            "setlocal DisableDelayedExpansion`r`n" +
            "set PYTHONUTF8=1`r`n" +
            "set PYTHONIOENCODING=utf-8`r`n" +
            "set `"TG_SIDECAR_PYTHON=%~dp0$shimRelToInstall\.venv\Scripts\python.exe`"`r`n" +
            "set `"TG_NATIVE_TG_BINARY=%~dp0$shimRelToInstall\bin\tg.exe`"`r`n" +
            "set `"TG_CMD_BRIDGE=%~dp0$shimRelToInstall\bin\tg-cmd-bridge.py`"`r`n" +
            "set TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR=$nativeFrontdoorRequestedFlavor`r`n" +
            "set TG_NATIVE_FRONTDOOR_FLAVOR=$nativeFrontdoorFlavor`r`n" +
            "set /a TG_CMD_SHIM_ARGC=0`r`n" +
            ":tg_arg_loop`r`n" +
            'if not "%~1"=="" goto tg_arg_keep' + "`r`n" +
            "if [%1]==[] goto tg_arg_done`r`n" +
            ":tg_arg_keep`r`n" +
            "set /a TG_CMD_SHIM_ARGC+=1`r`n" +
            'set "TG_CMD_SHIM_ARG_%TG_CMD_SHIM_ARGC%=%~1"' + "`r`n" +
            "shift`r`n" +
            "goto tg_arg_loop`r`n" +
            ":tg_arg_done`r`n" +
            '"%TG_SIDECAR_PYTHON%" -I -X utf8 "%TG_CMD_BRIDGE%"' + "`r`n"
        )
        $ps1ShimContent = @"
& (Join-Path `$PSScriptRoot "$shimRelToInstall\bin\tg.ps1") @args
exit `$LASTEXITCODE
"@
        Write-AsciiFile -Path $cmdShimPath -Value $cmdShimContent
        if (Test-Path -LiteralPath $nativeFrontdoorPath) {
            $bridgeVerified = $false
            $bridgeActualVersion = ""
            $bridgeExitCode = -1
            $bridgeTimedOut = $false
            $bridgeCopyError = $null
            $exeShimStagingPath = "$exeShimPath.staging.tmp"
            for ($bridgeAttempt = 1; $bridgeAttempt -le 3; $bridgeAttempt++) {
                $bridgeCopyError = $null
                $bridgeActualVersion = ""
                $bridgeExitCode = -1
                $bridgeTimedOut = $false
                try {
                    Copy-Item -LiteralPath $nativeFrontdoorPath -Destination $exeShimStagingPath -Force -ErrorAction Stop
                    $bridgeProbe = Invoke-BridgeVersionProbe -ExecutablePath $exeShimStagingPath -TimeoutMs 5000
                    $bridgeTimedOut = [bool]$bridgeProbe.TimedOut
                    $bridgeExitCode = [int]$bridgeProbe.ExitCode
                    $bridgeActualVersion = [string]$bridgeProbe.FirstLine
                    if ((!$bridgeTimedOut) -and ($bridgeExitCode -eq 0) -and ($bridgeActualVersion -eq $expectedBridgeVersion)) {
                        Move-Item -LiteralPath $exeShimStagingPath -Destination $exeShimPath -Force -ErrorAction Stop
                        Write-AsciiFile -Path $exeShimMarkerPath -Value "tensor-grep managed tg.exe bridge`r`n"
                        Write-Host "Installed Python subprocess tg.exe bridge: $exeShimPath ($bridgeActualVersion)"
                        $installedShimPaths += $exeShimPath
                        $bridgeVerified = $true
                        break
                    }
                } catch {
                    $bridgeCopyError = $_
                } finally {
                    if (Test-Path -LiteralPath $exeShimStagingPath) {
                        Remove-Item -LiteralPath $exeShimStagingPath -Force -ErrorAction SilentlyContinue
                    }
                }
                if ($bridgeAttempt -lt 3) {
                    Start-Sleep -Milliseconds 250
                }
            }
            if (!$bridgeVerified) {
                $bridgeDetail = if ($bridgeCopyError) {
                    "Error: $bridgeCopyError"
                } elseif ($bridgeTimedOut) {
                    "timed out probing '$exeShimPath --version'"
                } else {
                    "exit=$bridgeExitCode, actual '$bridgeActualVersion', expected '$expectedBridgeVersion'"
                }
                Write-Warning (
                    "Python subprocess tg.exe bridge could not be refreshed or verified at " +
                    "$exeShimPath ($bridgeDetail). Close any running tg.exe process and run: " +
                    "Copy-Item -LiteralPath '$nativeFrontdoorPath' -Destination '$exeShimPath' -Force"
                )
            }
        }
        Write-Utf8NoBomFile -Path $ps1ShimPath -Value $ps1ShimContent
        Write-BashFile -Path $bashShimPath -Value $frontdoorBashContent
        $installedShimPaths += $cmdShimPath
        $installedShimPaths += $ps1ShimPath
        $installedShimPaths += $bashShimPath
    }

    # Ensure user PATH resolves managed shims before stale Python Scripts entries.
    # Read the stored text: GetEnvironmentVariable expands %VAR%, and writing that back loses it.
    $environmentKey = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
    try {
        $userPath = $environmentKey.GetValue("Path", $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        if ($null -ne $userPath -and $userPath -isnot [string]) {
            Write-Warning "The user PATH registry value is not text, so it was not changed. Add these directories yourself: $($managedPathDirs -join ';')"
            $userPath = ""
        } else {
            $userPathKind = if ($null -ne $userPath) { $environmentKey.GetValueKind("Path") } else { "String" }
            $userPathParts = @()
            if ($userPath) {
                $userPathParts = $userPath -split ';' | ForEach-Object { $_.Trim() } | Where-Object { $_ }
            }
            $userPathParts = @($managedPathDirs + ($userPathParts | Where-Object { $managedPathDirs.TrimEnd('\') -notcontains [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') }))
            $userPath = ($userPathParts -join ';')
            if ($userPath.Contains('%')) { $userPathKind = "ExpandString" }
            $environmentKey.SetValue("Path", $userPath, $userPathKind)
            foreach ($managedPathDir in $managedPathDirs) {
                Write-Host "Ensured $managedPathDir is ahead of stale tg launchers on user PATH."
            }
            # A registry write notifies no one; setting and removing a variable tells running programs.
            $notifyName = "tensor-grep-notify-" + [guid]::NewGuid().ToString("N")
            [Environment]::SetEnvironmentVariable($notifyName, "1", "User")
            [Environment]::SetEnvironmentVariable($notifyName, [NullString]::Value, "User")
        }
    } finally {
        $environmentKey.Close()
    }
    # The launcher scan below needs real directories.
    $userPath = [Environment]::ExpandEnvironmentVariables([string]$userPath)

    # Ensure current process PATH resolves managed shims immediately.
    $currentPathParts = $env:Path -split ';' | ForEach-Object { $_.Trim() } | Where-Object { $_ }
    $currentPathParts = @($managedPathDirs + ($currentPathParts | Where-Object { $managedPathDirs -notcontains $_ }))
    $env:Path = ($currentPathParts -join ';')

    # Look for other tg launchers on PATH. The shim loop above already dealt with our own directories,
    # and everything below $installDir belongs to this installation.
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $effectivePathParts = ("$originalProcessPath;$machinePath;$userPath" -split ';') |
        ForEach-Object { $_.Trim().Trim('"').TrimEnd('\') } |
        Where-Object { $_ -and $managedPathDirs -notcontains $_ -and !$_.StartsWith("$installDir\", 'OrdinalIgnoreCase') } |
        Sort-Object -Unique
    Remove-StalePathLauncher -effectivePathParts $effectivePathParts -ownDirs $managedPathDirs

    # 6. Add Alias to both PowerShell 7 and Windows PowerShell profiles.
    $docsPath = [Environment]::GetFolderPath("MyDocuments")
    $profilePaths = @()
    if ($docsPath) {
        # Join-Path would stop the install if the drive of a redirected Documents folder is missing.
        $profilePaths = @("PowerShell", "WindowsPowerShell") | ForEach-Object {
            [System.IO.Path]::Combine($docsPath, $_, "Microsoft.PowerShell_profile.ps1")
        }
    } else {
        Write-Warning "Windows reports no Documents folder, so no PowerShell profile was changed. If tg does not run the new install, run $frontdoorPs1Path directly."
    }
    $aliasCommand = "function tg { & `"$frontdoorPs1Path`" @args }"
    # The two shells read a profile without a BOM differently; an ASCII line reads the same in both.
    if ($frontdoorPs1Path -match '[^ -~]|[$`]') {
        $aliasCommand = 'function tg { & "$env:USERPROFILE\.tensor-grep\bin\tg.ps1" @args }'
    }
    foreach ($profilePath in $profilePaths) {
        Update-TgProfile -Path $profilePath -Line $aliasCommand -Frontdoor $frontdoorPs1Path
    }

    # Ensure current session resolves tg to the newly installed front-door immediately.
    Remove-Item Alias:tg -ErrorAction SilentlyContinue
    $global:TensorGrepFrontdoorPs1 = $frontdoorPs1Path
    Set-Item -Path Function:\global:tg -Value { & $global:TensorGrepFrontdoorPs1 @args }
    Write-Host "Current session tg command now points to: $((Get-Command tg).Source)"
    Write-Host "Installed PATH shims:"
    Write-Host "  - $frontdoorCmdPath"
    $installedShimPaths | ForEach-Object { Write-Host "  - $_" }

    Write-Host "=========================================================="
    Write-Host " Installation complete! Try running: tg search `"ERROR`" ."
    & $frontdoorCmdPath --version
    if (-not (Get-Command rg -ErrorAction SilentlyContinue)) {
        Write-Host "Some search options, such as -l and --hidden, need ripgrep (rg), which was not found. Install it with: winget install BurntSushi.ripgrep.MSVC"
    }
    Write-Host "=========================================================="
}
finally {
    if ($script:activationInProgress -and -not $script:activationCommitted -and $script:activationInstallDir -and $script:activationBackupDir) {
        $preserveUnbacked = -not $script:activationPromotionStarted
        try {
            Restore-PreviousManagedInstall `
                -installDir $script:activationInstallDir `
                -backupInstallDir $script:activationBackupDir `
                -PreserveUnbacked:$preserveUnbacked
        } finally {
            $script:activationInProgress = $false
            $script:activationPromotionStarted = $false
        }
    }
    if ($uvTempDir -and (Test-Path -LiteralPath $uvTempDir)) {
        Remove-Item -LiteralPath $uvTempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($stagingInstallDir -and (Test-Path -LiteralPath $stagingInstallDir)) {
        Remove-Item -LiteralPath $stagingInstallDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -Path $originalPath) {
        Set-Location -Path $originalPath
        Write-Host "Returned to original directory: $originalPath"
    }
}
