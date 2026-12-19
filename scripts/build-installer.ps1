param(
    [string]$Suffix = 'beta'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    $init = Get-Content -Raw -Encoding UTF8 (Join-Path $root 'rdpdeck\__init__.py')
    if ($init -notmatch '__version__\s*=\s*"([^"]+)"') {
        throw 'Could not read __version__ from rdpdeck\__init__.py'
    }
    $version = $Matches[1]
    $setupBase = "RdpDeck-Setup-$version$Suffix"

    $required = @(
        'dist\RdpDeck.exe',
        'native\runtime\rdpdeck_host.dll',
        'installer\ChineseSimplified.isl',
        'installer\deps\vc_redist.x64.exe',
        'installer\deps\interception\install-interception.exe',
        'installer\deps\interception\interception.dll',
        'installer\deps\interception\LGPL-3.0.txt',
        'installer\deps\rdpwrap\RDPWInst.exe',
        'installer\deps\rdpwrap\rdpwrap.dll',
        'installer\deps\rdpwrap\rdpwrap.ini',
        'installer\deps\rdpwrap\RDP_CnC.exe',
        'LICENSE.Apache-2.0',
        "RELEASE-NOTES-v$version.md"
    )
    $missing = @($required | Where-Object { -not (Test-Path -LiteralPath (Join-Path $root $_)) })
    if ($missing.Count -gt 0) {
        throw ("Missing installer build inputs:`n  " + ($missing -join "`n  ") +
            "`nSee installer\README.md for dependency staging.")
    }

    $iscc = $null
    $cmd = Get-Command 'ISCC.exe' -ErrorAction SilentlyContinue
    if ($cmd) { $iscc = $cmd.Source }
    if (-not $iscc) {
        $candidates = @(
            (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
            (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
            (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
        )
        $iscc = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    }
    if (-not $iscc) {
        throw 'Inno Setup 6 (ISCC.exe) was not found. Install it from https://jrsoftware.org/isdl.php'
    }

    $iss = Join-Path $root 'installer\RdpDeck.iss'
    $log = Join-Path $env:TEMP 'rdpdeck-installer-build.log'
    & $iscc /Qp "/DMyAppVersion=$version" "/DMySetupBaseName=$setupBase" $iss *> $log
    if ($LASTEXITCODE -ne 0) {
        Get-Content -Encoding UTF8 $log | Select-Object -Last 40 | Write-Host
        throw "ISCC failed with exit code $LASTEXITCODE"
    }

    $output = Join-Path $root "releases\$setupBase.exe"
    if (-not (Test-Path -LiteralPath $output)) {
        throw "Expected installer was not produced: $output"
    }
    $sizeMB = [math]::Round((Get-Item -LiteralPath $output).Length / 1MB, 2)
    $hash = (Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText(
        "$output.sha256",
        "$hash  $setupBase.exe`n",
        (New-Object System.Text.UTF8Encoding($false))
    )
    Write-Host "Installer: $output"
    Write-Host "Size: $sizeMB MB"
    Write-Host "SHA256: $hash"
}
finally {
    Pop-Location
}
