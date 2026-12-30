# Elevated one-time installer for Viper PC GPT Live Worker (1080p / 15fps offload)
$ErrorActionPreference = "Stop"

$workDir = "C:\ProgramData\ViperWorker"
New-Item -ItemType Directory -Path $workDir -Force | Out-Null
$cfgPath = "$workDir\config.json"

# Generate or reuse 64-char random auth token (never printed)
if (Test-Path $cfgPath) {
    $existing = Get-Content $cfgPath -Raw | ConvertFrom-Json
    $authToken = $existing.auth_token
} else {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $authToken = -join ($bytes | ForEach-Object { $_.ToString("x2") })
}

$haToken = [Environment]::GetEnvironmentVariable("HA_TOKEN", "User")
if (-not $haToken) { $haToken = [Environment]::GetEnvironmentVariable("HA_TOKEN", "Machine") }
if (-not $haToken) { $haToken = $env:HA_TOKEN }
if (-not $haToken) { throw "HA_TOKEN environment variable not found." }

$cfg = @{
    host = "0.0.0.0"
    port = 8767
    auth_token = $authToken
    ha_url = "ws://192.168.4.36:8123/api/websocket"
    ha_token = $haToken
    video_fps = 10.0
    video_max_width = 1920
    enhance_video = $true
} | ConvertTo-Json -Depth 3

Set-Content -Path $cfgPath -Value $cfg -Encoding utf8
icacls.exe $cfgPath /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F" /grant "${env:USERNAME}:F" | Out-Null

# Disable conflicting automatic Python Inbound Block rules (default-deny still protects all other ports)
Get-NetFirewallRule -DisplayName "Python" -ErrorAction SilentlyContinue |
    Where-Object { $_.Action -eq "Block" -and $_.Direction -eq "Inbound" } |
    Disable-NetFirewallRule -ErrorAction SilentlyContinue

# Firewall rule restricted strictly to Home Assistant Green (LAN + Tailscale)
Remove-NetFirewallRule -DisplayName "Viper PC Live Worker" -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName "ViperPCLiveWorker" -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName "ViperPCLiveWorker" -Direction Inbound -Protocol TCP -LocalPort 8767 `
    -RemoteAddress @("192.168.4.36", "100.98.109.89") -Action Allow -Profile Any | Out-Null

# Scheduled task running as SYSTEM at startup
$taskName = "ViperPCLiveWorker"
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
$action = New-ScheduledTaskAction -Execute "$workDir\venv\Scripts\python.exe" `
    -Argument "C:\viper_publish_work\scripts\pc_live_worker.py" `
    -WorkingDirectory "C:\viper_publish_work"
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $taskName

# Configure Viper Core on Home Assistant Green without printing any secret
$body = @{
    openai_live_pc_worker_url = "ws://100.96.109.120:8767/live"
    openai_live_pc_worker_token = $authToken
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://homeassistant.local:8099/api/control/settings" -ContentType "application/json" -Body $body | Out-Null
Write-Host "PC Live Worker installed, started, firewalled to Green, and paired with Viper Core."
