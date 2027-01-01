# tray.ps1 - system tray controller for the Game Download Scheduler.
# Runs windowless (launched via launch-tray.vbs); shows a tray icon whose menu
# opens the web UI and triggers start/stop/sleep through the local HTTP API.
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$server = Join-Path $scriptDir 'server.py'
$configFile = Join-Path $scriptDir 'config.json'

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

function Get-Cfg {
    try { return (Get-Content -LiteralPath $configFile -Raw | ConvertFrom-Json) }
    catch { return $null }
}

function Get-BaseUrl($cfg) {
    $port = if ($cfg -and $cfg.port) { [int]$cfg.port } else { 8787 }
    $h = if ($cfg -and $cfg.bind_host -and $cfg.bind_host -notin @('127.0.0.1', '0.0.0.0')) {
        $cfg.bind_host
    } else { '127.0.0.1' }
    return "http://${h}:${port}"
}

function Get-AuthHeader($cfg) {
    if ($cfg -and $cfg.auth_password) {
        $pair = "$($cfg.auth_user):$($cfg.auth_password)"
        $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pair))
        return @{ Authorization = "Basic $b64" }
    }
    return @{}
}

function Invoke-Api($method, $path, $body) {
    $cfg = Get-Cfg
    $base = Get-BaseUrl $cfg
    $headers = Get-AuthHeader $cfg
    try {
        if ($method -eq 'GET') {
            return Invoke-RestMethod -Uri "$base$path" -Headers $headers -TimeoutSec 5
        }
        return Invoke-RestMethod -Uri "$base$path" -Method Post -Headers $headers `
            -Body $body -ContentType 'application/json' -TimeoutSec 5
    } catch { return $null }
}

function Test-Server { return ($null -ne (Invoke-Api 'GET' '/api/state' $null)) }

function Ensure-Server {
    if (Test-Server) { return }
    $pythonw = $null
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { $pythonw = $cmd.Source }
    if (-not $pythonw) {
        foreach ($c in @(
            'C:\Program Files\PyManager\pythonw.exe',
            (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\pythonw.exe'),
            (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\pythonw.exe'),
            (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\pythonw.exe')
        )) {
            if (Test-Path -LiteralPath $c) { $pythonw = $c; break }
        }
    }
    if (-not $pythonw) { return }
    Start-Process -FilePath $pythonw -ArgumentList "`"$server`"" `
        -WorkingDirectory $scriptDir -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Server) { return }
    }
}

function Stop-Server {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'game-scheduler' } |
        ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } catch {} }
}

Ensure-Server

$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = [System.Drawing.SystemIcons]::Application
$icon.Text = 'Game Download Scheduler'
$icon.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip

function Add-MenuItem($text, $action) {
    $mi = New-Object System.Windows.Forms.ToolStripMenuItem
    $mi.Text = $text
    $mi.Add_Click($action)
    [void]$menu.Items.Add($mi)
}

Add-MenuItem 'Open web UI' { Start-Process (Get-BaseUrl (Get-Cfg)) }
Add-MenuItem 'Start downloads now' { [void](Invoke-Api 'POST' '/api/action' '{"action":"start"}') }
Add-MenuItem 'Stop downloads' { [void](Invoke-Api 'POST' '/api/action' '{"action":"stop"}') }
Add-MenuItem 'Sleep PC' { [void](Invoke-Api 'POST' '/api/action' '{"action":"sleep"}') }
[void]$menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
Add-MenuItem 'Exit' {
    $icon.Visible = $false
    Stop-Server
    [System.Windows.Forms.Application]::Exit()
}

$icon.ContextMenuStrip = $menu
$icon.Add_DoubleClick({ Start-Process (Get-BaseUrl (Get-Cfg)) })

$icon.ShowBalloonTip(3000, 'Game Download Scheduler',
    'Running in the tray. Right-click the icon for options.',
    [System.Windows.Forms.ToolTipIcon]::Info)

[System.Windows.Forms.Application]::Run()
$icon.Visible = $false
$icon.Dispose()
