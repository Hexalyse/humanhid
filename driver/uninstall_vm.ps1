<#
.SYNOPSIS
    Removes kinputfilt from Keyboard/Mouse UpperFilters and deletes the service.
#>
[CmdletBinding()]
param(
    [switch]$Reboot
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    throw "Please run uninstall_vm.ps1 from an Administrator PowerShell."
}

function Remove-ClassUpperFilter {
    param([string]$ClassGuid)
    $regPath = "HKLM:\SYSTEM\CurrentControlSet\Control\Class\$ClassGuid"
    $current = (Get-ItemProperty -Path $regPath -Name UpperFilters -ErrorAction SilentlyContinue).UpperFilters
    if (-not $current) { return }
    $filtered = @($current | Where-Object { $_ -ne "kinputfilt" })
    Set-ItemProperty -Path $regPath -Name UpperFilters -Type MultiString -Value $filtered
    Write-Host "Updated $ClassGuid UpperFilters -> $($filtered -join ', ')"
}

Remove-ClassUpperFilter -ClassGuid "{4d36e96b-e325-11ce-bfc1-08002be10318}"
Remove-ClassUpperFilter -ClassGuid "{4d36e96f-e325-11ce-bfc1-08002be10318}"

& sc.exe delete kinputfilt | Out-Null

$SysDst = "$env:SystemRoot\System32\drivers\kinputfilt.sys"
if (Test-Path $SysDst) {
    Remove-Item $SysDst -Force -ErrorAction SilentlyContinue
}

Write-Host "kinputfilt removed. Reboot to fully detach from active input stacks."
if ($Reboot) {
    Restart-Computer -Force
}
