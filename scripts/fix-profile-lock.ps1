# Repair stale user-profile locks left behind by agent/app auto-start tasks.
#
# Symptom: HKLM\...\ProfileList\<SID>\State != 0 and/or the user's NTUSER.DAT is
# still mounted under HKU while that account has no session. Logging that account
# in from this state makes winlogon fail (event 4005) and the session hangs in
# "querying" forever - the wedge this project keeps hitting.
#
# What it does, per account (only accounts whose profile is locked/mounted):
#   1. reg unload HKU\<SID> (fails harmlessly if a process still holds it)
#   2. reset ProfileList State to 0
#   3. verify and report
# The current user's profile is always skipped.
#
# Usage (elevated):
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fix-profile-lock.ps1
#   ... -WhatIf     # report only
#   ... -User 004   # limit to one account
#
# ASCII-only on purpose: PowerShell parses BOM-less scripts as ANSI, so Chinese
# comments break the parser.

param(
    [string]$User = "",
    [switch]$WhatIf
)

$ErrorActionPreference = 'Stop'
$logPath = Join-Path $env:ProgramData 'RdpDeck\profile_clean.log'
$script:lines = @()

function Say([string]$m) {
    Write-Host $m
    $script:lines += $m
}

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'ERROR: administrator rights required.' -ForegroundColor Red
    exit 1
}

$me = $id.User.Value
$profiles = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList'
$fixed = 0
$blocked = 0

# Users that are actually logged on right now (interactive / remote / cached).
# Their profile hive is legitimately loaded and must NOT be touched - checking
# only State=0/Loaded=True is not enough, because a healthy logged-on account
# also has State=0 and Loaded=True.
$activeSids = @{}
try {
    $logonTypes = @{}
    Get-CimInstance Win32_LogonSession -ErrorAction Stop | ForEach-Object {
        $logonTypes[$_.LogonId] = $_.LogonType
    }
    Get-CimInstance Win32_LoggedOnUser -ErrorAction Stop | ForEach-Object {
        $type = $logonTypes[$_.Dependent.LogonId]
        if ($type -eq 2 -or $type -eq 10 -or $type -eq 11) {
            $activeSids[$_.Antecedent.SID] = $true
        }
    }
} catch {
    Write-Warning "Could not enumerate logon sessions: $($_.Exception.Message)"
}

Say ("=== fix-profile-lock {0} ===" -f (Get-Date -Format s))

foreach ($key in Get-ChildItem $profiles -ErrorAction SilentlyContinue) {
    $sid = $key.PSChildName
    if ($sid -eq $me) { continue }
    $props = Get-ItemProperty $key.PSPath -ErrorAction SilentlyContinue
    $path = $props.ProfileImagePath
    if (-not $path) { continue }
    $name = Split-Path $path -Leaf
    if ($User -and ($name -ne $User)) { continue }
    if ($path -notmatch '\\Users\\') { continue }          # skip system profiles

    $state = 0
    if ($null -ne $props.State) { $state = [int]$props.State }
    $loaded = $false
    $ci = Get-CimInstance Win32_UserProfile -ErrorAction SilentlyContinue |
        Where-Object { $_.SID -eq $sid }
    if ($ci) { $loaded = [bool]$ci.Loaded }
    if ($state -eq 0 -and -not $loaded) { continue }        # healthy, skip

    if ($activeSids.ContainsKey($sid)) {
        Say ("--- {0}  SID={1}  State={2}  Loaded={3}" -f $name, $sid, $state, $loaded)
        Say '    RESULT: account is logged on right now - skipped'
        continue
    }

    Say ("--- {0}  SID={1}  State={2}  Loaded={3}" -f $name, $sid, $state, $loaded)
    if ($WhatIf) {
        Say '    [WhatIf] would unload hive and reset State'
        continue
    }

    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & reg.exe unload ("HKU\" + $sid) 2>&1
        Say ("    reg unload -> {0}" -f (($out | Out-String).Trim()))
    } catch {
        Say ("    reg unload threw: {0}" -f $_.Exception.Message)
    } finally {
        $ErrorActionPreference = $prev
    }

    try {
        Set-ItemProperty -Path (Join-Path $profiles $sid) -Name State -Value 0 -Type DWord
    } catch {
        Say ("    State reset failed: {0}" -f $_.Exception.Message)
    }

    $after = (Get-ItemProperty (Join-Path $profiles $sid) -ErrorAction SilentlyContinue).State
    $ci2 = Get-CimInstance Win32_UserProfile -ErrorAction SilentlyContinue |
        Where-Object { $_.SID -eq $sid }
    $loaded2 = $false
    if ($ci2) { $loaded2 = [bool]$ci2.Loaded }
    Say ("    after: State={0} Loaded={1}" -f $after, $loaded2)

    if ([int]$after -eq 0 -and -not $loaded2) {
        $fixed++
        Say '    RESULT: cleaned'
    } else {
        $blocked++
        Say '    RESULT: still used by a process - reboot required'
    }
}

Say ("=== done: cleaned={0} blocked={1} ===" -f $fixed, $blocked)
$dir = Split-Path $logPath -Parent
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$script:lines | Set-Content -Path $logPath -Encoding UTF8
Write-Host "log: $logPath"
if ($blocked -gt 0) { exit 2 }
exit 0
