# Fetch the third-party runtime needed to run RdpDeck from a source checkout.
#
# The repository intentionally contains no binaries. This script downloads the
# pinned release asset, which carries the complete native\runtime folder
# (FreeRDP, FFmpeg, OpenSSL, zlib, VC++ runtime and the prebuilt rdpdeck_host.dll)
# and copies it into native\runtime.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fetch-deps.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fetch-deps.ps1 -Force      # refresh an existing copy
#
# Note: to *build* native\rdpdeck_host.dll yourself you need the FreeRDP
# development tree; see README (source build). This script only provides the
# prebuilt runtime so a checkout can actually run.
#
# This file is ASCII-only on purpose: Windows PowerShell reads BOM-less scripts
# as ANSI, and non-ASCII comments then break the parser. That is exactly what
# broke the previous version of this script.

param([switch]$Force)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $root 'native\runtime'

# Pinned artifact: bump together with __version__ / release notes.
$Release = 'v2.1.1beta'
$Asset = 'RdpDeck-2.1.1-win-x64.zip'
$Sha256 = 'a628612533fb27fafbc038ce232636c8482927dee5f220a7af01950450ebec96'
$Url = "https://github.com/klilgl/rdpdeck/releases/download/$Release/$Asset"

$hostDll = Join-Path $runtime 'rdpdeck_host.dll'
if ((Test-Path $hostDll) -and (-not $Force)) {
    Write-Host "native\runtime already populated (use -Force to refresh)."
    exit 0
}

Write-Host "Downloading $Asset ($Release) ..."
$zip = Join-Path $env:TEMP $Asset
$attempts = 3
for ($i = 1; $i -le $attempts; $i++) {
    try {
        Invoke-WebRequest -Uri $Url -OutFile $zip -UseBasicParsing
        break
    } catch {
        Write-Warning "Attempt $i/$attempts failed: $($_.Exception.Message)"
        Start-Sleep -Seconds (2 * $i)
        if ($i -eq $attempts) {
            throw ("Download failed after $attempts attempts.`n" +
                   "Get it manually: $Url`n" +
                   "then copy 'RdpDeck\native\runtime' into this repository.")
        }
    }
}

$hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
if ($hash -ne $Sha256) {
    throw "SHA256 mismatch for $Asset`n  got      $hash`n  expected $Sha256"
}

$tmp = Join-Path $env:TEMP ('rdpdeck-deps-' + [guid]::NewGuid().ToString('N'))
try {
    Expand-Archive -Path $zip -DestinationPath $tmp -Force
    $src = Join-Path $tmp 'RdpDeck\native\runtime'
    if (-not (Test-Path $src)) {
        throw "Unexpected archive layout: $src not found."
    }
    New-Item -ItemType Directory -Force -Path $runtime | Out-Null
    # Destination already exists, so this preserves subdirectories (ossl-modules).
    Copy-Item -Path (Join-Path $src '*') -Destination $runtime -Recurse -Force
} finally {
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item $zip -Force -ErrorAction SilentlyContinue
}

$count = (Get-ChildItem $runtime -Recurse -File -ErrorAction SilentlyContinue | Measure-Object).Count
Write-Host ""
Write-Host "Done. native\runtime now has $count files."
if (-not (Test-Path (Join-Path $runtime 'ossl-modules\legacy.dll'))) {
    Write-Warning "ossl-modules\legacy.dll is missing; OpenSSL legacy provider will be unavailable."
}

Write-Host ""
Write-Host "Next steps:"
Write-Host "  1) python -m rdpdeck env         # environment self-check"
Write-Host "  2) powershell -NoProfile -ExecutionPolicy Bypass -File scripts\check-env.ps1"
Write-Host "  3) run elevated: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-admin.ps1"
