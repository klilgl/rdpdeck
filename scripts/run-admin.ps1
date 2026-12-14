# Launch RdpDeck with administrator rights (source mode).
#
# Usage (any normal PowerShell, from the repo root):
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-admin.ps1
#
# It asks for UAC and then runs entry.py elevated.
# Administrator is required: creating/logging off Windows sessions, schtasks,
# cmdkey and the RDPWrap state checks all need it, otherwise login fails.
#
# (This file is intentionally ASCII-only: PowerShell reads BOM-less scripts as
#  ANSI, and non-ASCII comments then break parsing.)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$entry = Join-Path $root "entry.py"
if (-not (Test-Path $entry)) {
    throw "entry.py not found: $entry"
}

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) {
    throw "python not found. Install Python 3.10+ and add it to PATH."
}

# -WorkingDirectory matters: in source mode the rdpdeck package is located
# relative to the repo root, not to System32.
$argument = '"{0}"' -f $entry
Start-Process -FilePath $python -Verb RunAs -ArgumentList $argument -WorkingDirectory $root
