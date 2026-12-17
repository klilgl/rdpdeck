# Build and verify the Windows release package.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1 -SkipTests
#
# The script builds dist\RdpDeck.exe, stages the release folder under
# releases\RdpDeck-<version>\RdpDeck, verifies the bundled native runtime and
# Python dependencies, zips the folder, re-extracts the zip and compares every
# file by SHA256.

param(
    [switch]$SkipBuild,
    [switch]$SkipTests
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if ($env:OS -ne 'Windows_NT') {
    throw 'build-release.ps1 only supports Windows.'
}

$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if ($null -eq $pythonCmd) {
    throw 'python was not found in PATH.'
}

$initFile = Join-Path $root 'rdpdeck\__init__.py'
$match = Select-String -Path $initFile -Pattern '^__version__\s*=\s*"([^"]+)"' -Encoding UTF8 |
    Select-Object -First 1
if ($null -eq $match) {
    throw 'Could not read __version__ from rdpdeck\__init__.py.'
}
$version = $match.Matches[0].Groups[1].Value
$notesName = "RELEASE-NOTES-v$version.md"
$notesPath = Join-Path $root $notesName
if (-not (Test-Path -LiteralPath $notesPath)) {
    throw "Missing release notes: $notesName"
}

$runtimeSrc = Join-Path $root 'native\runtime'
$requiredRuntime = @(
    'rdpdeck_host.dll',
    'freerdp3.dll',
    'freerdp-client3.dll',
    'wfreerdp-client3.dll',
    'winpr3.dll',
    'winpr-tools3.dll',
    'avcodec-63.dll',
    'avformat-63.dll',
    'avutil-61.dll',
    'swscale-10.dll',
    'swresample-7.dll',
    'libcrypto-3-x64.dll',
    'libssl-3-x64.dll',
    'ossl-modules\legacy.dll',
    'zlib.dll',
    'concrt140.dll',
    'msvcp140.dll',
    'msvcp140_1.dll',
    'msvcp140_2.dll',
    'msvcp140_atomic_wait.dll',
    'msvcp140_codecvt_ids.dll',
    'vcruntime140.dll',
    'vcruntime140_1.dll'
)
$requiredDocs = @(
    'README.md',
    'INSTALL.md',
    'LICENSE',
    'LICENSE.LGPLv3',
    'NOTICES.md',
    'COMPLIANCE.md',
    $notesName
)

Write-Host "RdpDeck $version release build"
Write-Host "Root: $root"

if (-not $SkipTests) {
    Write-Host ''
    Write-Host 'Running verification...'
    & python -m compileall -q rdpdeck
    if ($LASTEXITCODE -ne 0) { throw 'compileall failed.' }
    & python (Join-Path $root 'docs\verify_qt_ui_logic.py')
    if ($LASTEXITCODE -ne 0) { throw 'verify_qt_ui_logic.py failed.' }
    & python (Join-Path $root 'docs\verify_script_api_logic.py')
    if ($LASTEXITCODE -ne 0) { throw 'verify_script_api_logic.py failed.' }
}

foreach ($rel in $requiredRuntime) {
    $path = Join-Path $runtimeSrc $rel
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Missing runtime dependency: native\runtime\$rel"
    }
}
$emptyRuntime = @(Get-ChildItem -LiteralPath $runtimeSrc -Recurse -File |
    Where-Object { $_.Length -le 0 })
if ($emptyRuntime.Count -gt 0) {
    throw 'native\runtime contains empty files.'
}
$runtimeCount = @(Get-ChildItem -LiteralPath $runtimeSrc -Recurse -File).Count
Write-Host "Runtime dependency set: $runtimeCount files."

$loaderPath = Join-Path $env:TEMP 'rdpdeck-release-dll-check.py'
$loaderCode = @'
import ctypes
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
handles = [os.add_dll_directory(str(root))]
os.environ["OPENSSL_MODULES"] = str(root / "ossl-modules")
names = [
    "avutil-61.dll", "swresample-7.dll", "swscale-10.dll",
    "avcodec-63.dll", "avformat-63.dll",
    "libcrypto-3-x64.dll", "libssl-3-x64.dll", "zlib.dll",
    "winpr3.dll", "winpr-tools3.dll",
    "freerdp3.dll", "freerdp-client3.dll", "wfreerdp-client3.dll",
    "rdpdeck_host.dll",
]
for name in names:
    ctypes.CDLL(str(root / name))
print("Loaded %d runtime DLLs." % len(names))
'@
Set-Content -LiteralPath $loaderPath -Value $loaderCode -Encoding UTF8
& python $loaderPath $runtimeSrc
if ($LASTEXITCODE -ne 0) { throw 'native runtime DLL dependency check failed.' }

$exePath = Join-Path $root 'dist\RdpDeck.exe'
if (-not $SkipBuild) {
    Write-Host ''
    Write-Host 'Building RdpDeck.exe with PyInstaller...'
    $buildLog = Join-Path $env:TEMP 'rdpdeck-release-pyinstaller.log'
    $savedErrorAction = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & python -m PyInstaller --noconfirm --clean RdpDeck.spec *> $buildLog
    $buildExit = $LASTEXITCODE
    $ErrorActionPreference = $savedErrorAction
    if ($buildExit -ne 0) {
        Get-Content -LiteralPath $buildLog -Tail 60
        throw 'PyInstaller build failed.'
    }
    Write-Host "PyInstaller build OK. Log: $buildLog"
}
if (-not (Test-Path -LiteralPath $exePath)) {
    throw "Missing built executable: $exePath"
}
if ((Get-Item -LiteralPath $exePath).Length -lt 10MB) {
    throw 'RdpDeck.exe is unexpectedly small.'
}

$releases = Join-Path $root 'releases'
$versionDir = Join-Path $releases "RdpDeck-$version"
$stageRoot = Join-Path $versionDir 'RdpDeck'
$zipPath = Join-Path $releases "RdpDeck-$version-win-x64.zip"

$releasesFull = [System.IO.Path]::GetFullPath($releases)
$versionDirFull = [System.IO.Path]::GetFullPath($versionDir)
if (-not $versionDirFull.StartsWith($releasesFull, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'Refusing to remove a staging path outside releases\.'
}
if (Test-Path -LiteralPath $versionDir) {
    Remove-Item -LiteralPath $versionDir -Recurse -Force
}
if (Test-Path -LiteralPath $zipPath) {
    Remove-Item -LiteralPath $zipPath -Force
}
New-Item -ItemType Directory -Force -Path $stageRoot | Out-Null

Copy-Item -LiteralPath $exePath -Destination (Join-Path $stageRoot 'RdpDeck.exe') -Force

$stagedRuntime = Join-Path $stageRoot 'native\runtime'
New-Item -ItemType Directory -Force -Path $stagedRuntime | Out-Null
Copy-Item -Path (Join-Path $runtimeSrc '*') -Destination $stagedRuntime -Recurse -Force

$docsSrc = Join-Path $root 'docs'
$docsDest = Join-Path $stageRoot 'docs'
New-Item -ItemType Directory -Force -Path $docsDest | Out-Null
Get-ChildItem -LiteralPath $docsSrc -Recurse -File |
    Where-Object { $_.FullName -notmatch '\\__pycache__\\' } |
    ForEach-Object {
        $rel = $_.FullName.Substring($docsSrc.Length)
        if ($rel.StartsWith('\')) { $rel = $rel.Substring(1) }
        $dest = Join-Path $docsDest $rel
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
        Copy-Item -LiteralPath $_.FullName -Destination $dest -Force
    }

$patchesSrc = Join-Path $root 'patches'
$patchesDest = Join-Path $stageRoot 'patches'
New-Item -ItemType Directory -Force -Path $patchesDest | Out-Null
Copy-Item -Path (Join-Path $patchesSrc '*') -Destination $patchesDest -Recurse -Force

foreach ($name in $requiredDocs) {
    $src = Join-Path $root $name
    if (-not (Test-Path -LiteralPath $src)) {
        throw "Missing release document: $name"
    }
    Copy-Item -LiteralPath $src -Destination (Join-Path $stageRoot $name) -Force
}

$stageExe = Join-Path $stageRoot 'RdpDeck.exe'
if ((Get-FileHash -LiteralPath $exePath).Hash -ne
    (Get-FileHash -LiteralPath $stageExe).Hash) {
    throw 'Staged RdpDeck.exe does not match dist\RdpDeck.exe.'
}
foreach ($rel in $requiredRuntime) {
    $src = Join-Path $runtimeSrc $rel
    $dst = Join-Path $stagedRuntime $rel
    if (-not (Test-Path -LiteralPath $dst)) {
        throw "Staged runtime is missing: $rel"
    }
    if ((Get-FileHash -LiteralPath $src).Hash -ne
        (Get-FileHash -LiteralPath $dst).Hash) {
        throw "Staged runtime file differs: $rel"
    }
}

$runtimeFileCount = @(Get-ChildItem -LiteralPath $stagedRuntime -Recurse -File).Count
$stageCount = @(Get-ChildItem -LiteralPath $stageRoot -Recurse -File).Count
$cacheFiles = @(Get-ChildItem -LiteralPath $stageRoot -Recurse -Force |
    Where-Object { $_.Name -eq '__pycache__' -or $_.Extension -eq '.pyc' })
if ($cacheFiles.Count -gt 0) {
    throw 'Release staging contains Python cache files.'
}
Write-Host "Staged $stageCount files ($runtimeFileCount runtime files)."

& python $loaderPath $stagedRuntime
if ($LASTEXITCODE -ne 0) { throw 'staged runtime DLL dependency check failed.' }

Write-Host ''
Write-Host 'Compressing release package...'
Compress-Archive -Path $stageRoot -DestinationPath $zipPath -CompressionLevel Optimal -Force

$verifyDir = Join-Path $env:TEMP ('rdpdeck-release-verify-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $verifyDir | Out-Null
try {
    Expand-Archive -LiteralPath $zipPath -DestinationPath $verifyDir -Force
    $verifyRoot = Join-Path $verifyDir 'RdpDeck'
    if (-not (Test-Path -LiteralPath $verifyRoot)) {
        throw 'Zip root RdpDeck\ is missing.'
    }
    $stageFiles = @(Get-ChildItem -LiteralPath $stageRoot -Recurse -File)
    $zipFiles = @(Get-ChildItem -LiteralPath $verifyRoot -Recurse -File)
    if ($stageFiles.Count -ne $zipFiles.Count) {
        throw 'Extracted zip file count does not match the staged folder.'
    }
    foreach ($file in $stageFiles) {
        $rel = $file.FullName.Substring($stageRoot.Length)
        if ($rel.StartsWith('\')) { $rel = $rel.Substring(1) }
        $other = Join-Path $verifyRoot $rel
        if (-not (Test-Path -LiteralPath $other)) {
            throw "Zip is missing: $rel"
        }
        if ($file.Length -ne (Get-Item -LiteralPath $other).Length -or
            (Get-FileHash -LiteralPath $file.FullName).Hash -ne
            (Get-FileHash -LiteralPath $other).Hash) {
            throw "Zip content mismatch: $rel"
        }
    }
    Write-Host 'Zip verification OK (all files match, including runtime DLLs).'
}
finally {
    Remove-Item -LiteralPath $verifyDir -Recurse -Force -ErrorAction SilentlyContinue
}

$sha = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLower()
$shaPath = "$zipPath.sha256"
Set-Content -LiteralPath $shaPath -Value "$sha  RdpDeck-$version-win-x64.zip" -Encoding ASCII
$sizeMb = [math]::Round((Get-Item -LiteralPath $zipPath).Length / 1MB, 2)

Write-Host ''
Write-Host "Release package: $zipPath"
Write-Host "Size: $sizeMb MB"
Write-Host "SHA256: $sha"
Write-Host "Checksum: $shaPath"
Write-Host "Stage: $stageRoot"
