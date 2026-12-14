# Check whether this checkout can actually run RdpDeck, and say what is missing.
#
# Usage (normal PowerShell is fine; elevation is only needed to run the app):
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\check-env.ps1
#
# ASCII-only on purpose: Windows PowerShell parses BOM-less scripts as ANSI, so
# non-ASCII comments break the parser.

$ErrorActionPreference = 'Continue'

$root = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $root 'native\runtime'
$problems = @()
$warnings = @()

function Line([string]$label, [string]$state, [string]$detail) {
    Write-Host ("  {0,-22} {1,-5} {2}" -f $label, $state, $detail)
}

Write-Host "=== RdpDeck environment check ==="
Write-Host "  repo: $root"
Write-Host ""

# ---- Python ----------------------------------------------------------------
$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) {
    Line 'Python' 'FAIL' 'python not on PATH; install Python 3.10+ (3.12+ recommended)'
    $problems += 'python missing'
} else {
    $ver = (& $python --version 2>&1) -join ''
    Line 'Python' 'ok' "$ver  ($python)"
}

# ---- elevation -------------------------------------------------------------
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($id)
$admin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($admin) { Line 'administrator' 'ok' 'running elevated' }
else { Line 'administrator' 'warn' 'not elevated; logon/logoff will fail (start via scripts\run-admin.ps1)' }

# ---- native host + runtime -------------------------------------------------
$hostDll = Join-Path $runtime 'rdpdeck_host.dll'
if (Test-Path $hostDll) {
    $size = [math]::Round((Get-Item $hostDll).Length / 1KB)
    Line 'rdpdeck_host.dll' 'ok' "$size KB"
} else {
    Line 'rdpdeck_host.dll' 'FAIL' 'missing -> run: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fetch-deps.ps1'
    $problems += 'native host dll missing'
}

$freerdp = Join-Path $runtime 'freerdp3.dll'
if (Test-Path $freerdp) { Line 'FreeRDP runtime' 'ok' 'present' }
else { Line 'FreeRDP runtime' 'FAIL' 'missing -> run scripts\fetch-deps.ps1'; $problems += 'freerdp missing' }

$avcodec = Join-Path $runtime 'avcodec-63.dll'
if (Test-Path $avcodec) { Line 'FFmpeg runtime' 'ok' 'present' }
else { Line 'FFmpeg runtime' 'warn' 'missing; H.264/AVC decoding will not work' }

if (Test-Path (Join-Path $runtime 'ossl-modules\legacy.dll')) {
    Line 'OpenSSL legacy' 'ok' 'ossl-modules\legacy.dll present'
} else {
    Line 'OpenSSL legacy' 'warn' 'ossl-modules\legacy.dll missing'
    $warnings += 'openssl legacy provider'
}

# ---- backends available in a source checkout -------------------------------
$sdl = Join-Path $root 'tools\freerdp\bin\sdl-freerdp.exe'
$activex = Join-Path $root 'tools\RdpHost.exe'
Line 'overlay backend' $(if (Test-Path $sdl) { 'ok' } else { 'n/a' }) $(if (Test-Path $sdl) { $sdl } else { 'sdl-freerdp.exe not in repo; overlay backend unavailable' })
Line 'ActiveX backend' $(if (Test-Path $activex) { 'ok' } else { 'n/a' }) $(if (Test-Path $activex) { $activex } else { 'tools\RdpHost.exe not in repo; falls back to mstsc' })

# ---- Windows / RDPWrap / Interception --------------------------------------
Line 'Windows' 'info' ((Get-CimInstance Win32_OperatingSystem).Caption)
$rdpwrap = 'C:\Program Files\RDP Wrapper'
if (Test-Path $rdpwrap) { Line 'RDPWrap' 'ok' $rdpwrap }
else {
    Line 'RDPWrap' 'FAIL' 'not installed; multi-session needs it (see README disclaimer)'
    $problems += 'RDPWrap missing'
}

$kbd = Get-Service keyboard -ErrorAction SilentlyContinue
$mouse = Get-Service mouse -ErrorAction SilentlyContinue
if ($kbd -and $mouse -and $kbd.Status -eq 'Running' -and $mouse.Status -eq 'Running') {
    Line 'Interception' 'ok' 'keyboard/mouse services running'
} else {
    Line 'Interception' 'warn' 'driver not running; clicks fall back to SendInput (games may ignore)'
    $warnings += 'Interception driver'
}

$interceptionDll = 'C:\Users\Public\RdpDeck\interception.dll'
if (Test-Path $interceptionDll) { Line 'interception.dll' 'ok' $interceptionDll }
else { Line 'interception.dll' 'warn' 'copy x64 interception.dll to C:\Users\Public\RdpDeck\' }

Write-Host ""
if ($problems.Count -eq 0) {
    Write-Host "Result: ready. Start elevated with: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-admin.ps1"
} else {
    Write-Host "Result: $($problems.Count) blocking issue(s):"
    $problems | ForEach-Object { Write-Host "  - $_" }
    Write-Host ""
    Write-Host "Quick fix for the usual case (runtime not fetched):"
    Write-Host "  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fetch-deps.ps1"
}
if ($warnings.Count -gt 0) {
    Write-Host ""
    Write-Host "Non-blocking: $($warnings -join ', ')"
}
exit $(if ($problems.Count -eq 0) { 0 } else { 1 })
