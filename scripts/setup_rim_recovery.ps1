# Run as Administrator (one-time setup) to pair Home Assistant Green SSH key
# and enable automatic crash recovery for Remote Incident Manager (RIM Host).
$ErrorActionPreference = "Stop"

$pubKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAoJChdNHKKJvrClYmwiHopDUOqOuB7mcduzjzwMbGFc ha-green-corydesktop-recovery"
$authFile = "C:\ProgramData\ssh\administrators_authorized_keys"

# 1. Add Home Assistant Green public key to administrators_authorized_keys with strict ACLs
if (-not (Test-Path "C:\ProgramData\ssh")) {
    New-Item -ItemType Directory -Path "C:\ProgramData\ssh" -Force | Out-Null
}
if (-not (Test-Path $authFile)) {
    New-Item -ItemType File -Path $authFile -Force | Out-Null
}
$existing = Get-Content $authFile -ErrorAction SilentlyContinue
if ($existing -notcontains $pubKey) {
    Add-Content -Path $authFile -Value $pubKey -Encoding ascii
}
icacls.exe $authFile /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F" | Out-Null

# 2. Configure automatic Windows Service Recovery on RIM Host
sc.exe failure "RIM Host" reset= 60 actions= restart/5000/restart/10000/restart/30000 | Out-Null
sc.exe failureflag "RIM Host" 1 | Out-Null

# 3. Install clean recovery helper scripts in C:\ProgramData\ViperRecovery
$recDir = "C:\ProgramData\ViperRecovery"
New-Item -ItemType Directory -Path $recDir -Force | Out-Null

@'
$ErrorActionPreference = "SilentlyContinue"
Stop-Service -Name "RIM Host" -Force
Start-Sleep -Seconds 2
Get-Process -Name "rim-host-service", "Remote Incident Manager" | Stop-Process -Force
Start-Sleep -Seconds 2
Start-Service -Name "RIM Host"
Start-Sleep -Seconds 2
$svc = Get-Service -Name "RIM Host"
Write-Output "RIM Host status: $($svc.Status)"
'@ | Set-Content -Path "$recDir\restart_rim.ps1" -Encoding ascii

@'
shutdown.exe /r /f /t 5 /c "Remote recovery reboot triggered from Home Assistant"
Write-Output "Forced reboot scheduled in 5 seconds."
'@ | Set-Content -Path "$recDir\reboot_pc.ps1" -Encoding ascii

Write-Host "Setup complete: SSH key paired, RIM Host auto-recovery enabled, and recovery scripts installed."
