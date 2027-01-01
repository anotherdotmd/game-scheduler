<#
.SYNOPSIS
    Installs the Game Download Scheduler for the current user (no admin needed).

.DESCRIPTION
    - Registers a per-user Task Scheduler entry that starts the tray app at logon
      (limited privilege, no elevation prompt, no console window).
    - Sets config.json "bind_host" to "auto" so the web UI binds to this PC's LAN
      IP automatically (works on any IP / subnet).
    - Adds a firewall rule opening TCP 8787 to the PC's current subnet only
      (the detected CIDR, e.g. 10.9.0.0/24). Works on any IP range without
      hardcoding. This one step needs elevation; skipped if not elevated.

.PARAMETER Uninstall
    Remove the scheduled task and firewall rule.
#>
param([switch]$Uninstall)

$ErrorActionPreference = 'Stop'
$taskName = 'GameDownloadScheduler'
$ruleName = 'Game Download Scheduler (TCP 8787)'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$server = Join-Path $scriptDir 'server.py'
$trayVbs = Join-Path $scriptDir 'launch-tray.vbs'
$configFile = Join-Path $scriptDir 'config.json'

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        Write-Host "Removed scheduled task '$taskName'."
    } else {
        Write-Host "Scheduled task '$taskName' is not registered."
    }
    if (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue) {
        Remove-NetFirewallRule -DisplayName $ruleName
        Write-Host "Removed firewall rule '$ruleName'."
    }
    return
}

if (-not (Test-Path -LiteralPath $server)) { throw "server.py not found at $server" }
if (-not (Test-Path -LiteralPath $trayVbs)) { throw "launch-tray.vbs not found at $trayVbs" }

function Get-PrimaryIPv4 {
    $route = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        Sort-Object { $_.RouteMetric + $_.InterfaceMetric } | Select-Object -First 1
    if ($route) {
        $ip = Get-NetIPAddress -InterfaceIndex $route.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } |
            Select-Object -First 1
        if ($ip) { return $ip }
    }
    return Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } |
        Select-Object -First 1
}

function Get-SubnetCidr($ipInfo) {
    $b = ([System.Net.IPAddress]::Parse($ipInfo.IPAddress)).GetAddressBytes()
    $prefix = [int]$ipInfo.PrefixLength
    $ipInt = ([uint64]$b[0] -shl 24) -bor ([uint64]$b[1] -shl 16) -bor ([uint64]$b[2] -shl 8) -bor [uint64]$b[3]
    $mask = if ($prefix -eq 0) { [uint64]0 } else { ([uint64]4294967295 -shl (32 - $prefix)) -band [uint64]4294967295 }
    $net = $ipInt -band $mask
    return ("{0}.{1}.{2}.{3}/{4}" -f (($net -shr 24) -band 255), (($net -shr 16) -band 255), (($net -shr 8) -band 255), ($net -band 255), $prefix)
}

$lanIp = Get-PrimaryIPv4
$subnet = if ($lanIp) { Get-SubnetCidr $lanIp } else { $null }

# Write config.json with bind_host = auto, preserving any existing settings.
$defaults = [ordered]@{
    enabled = $false; start_time = '01:00'; stop_time = '07:00'
    launch_steam = $true; launch_epic = $true; steam_apps = @()
    close_launchers_on_stop = $true; sleep_on_stop = $true
    sleep_grace_minutes = 60; bind_host = 'auto'; auth_user = 'admin'
    auth_password = ''; port = 8787
}
$obj = $null
if (Test-Path -LiteralPath $configFile) {
    try { $obj = Get-Content -LiteralPath $configFile -Raw | ConvertFrom-Json } catch { $obj = $null }
}
if ($null -eq $obj) { $obj = [pscustomobject]$defaults }
$obj | Add-Member -NotePropertyName bind_host -NotePropertyValue 'auto' -Force
$json = $obj | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText($configFile, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "Set config.json bind_host = auto."

# Task: run the hidden tray launcher (wscript -> powershell hidden -> tray.ps1).
$action = New-ScheduledTaskAction -Execute 'wscript.exe' `
    -Argument "//nologo `"$trayVbs`"" -WorkingDirectory $scriptDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME `
    -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force `
    -Description 'Starts the Steam/Epic game download scheduler tray app at logon (limited privilege, no admin).' | Out-Null
Write-Host "Registered scheduled task '$taskName' (at logon, limited privilege, no elevation)."

# Firewall: allow TCP 8787 from the PC's current subnet only (detected CIDR).
$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin -and $subnet) {
    if (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue) {
        Remove-NetFirewallRule -DisplayName $ruleName
    }
    New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP `
        -LocalPort 8787 -RemoteAddress $subnet -Action Allow -Profile Any | Out-Null
    Write-Host "Added firewall rule '$ruleName' (TCP 8787 from $subnet)."
} elseif (-not $isAdmin) {
    Write-Warning "Not elevated: skipped firewall rule for TCP 8787. Run once as admin to allow LAN access."
} else {
    Write-Warning "No LAN IPv4 detected; skipped firewall rule."
}

if ($lanIp) {
    Write-Host "LAN URL: http://$($lanIp.IPAddress):8787/  (subnet $subnet, bind_host=auto)"
} else {
    Write-Host "No LAN IPv4 detected; the UI will bind to 127.0.0.1 until a network is available."
}
Write-Host "Start it now without rebooting:  Start-ScheduledTask -TaskName '$taskName'"
