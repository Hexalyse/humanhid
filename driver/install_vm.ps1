<#
.SYNOPSIS
    Installs kinputfilt.sys inside a Windows test VM (requires Administrator + testsigning on).
#>
[CmdletBinding()]
param(
    [string]$PackageDir = $PSScriptRoot,
    [switch]$KeyboardOnly,
    [switch]$MouseOnly,
    [switch]$Reboot
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    throw "Please run install_vm.ps1 from an Administrator PowerShell inside the test VM."
}

$SysSrc = Join-Path $PackageDir "kinputfilt.sys"
$CerSrc = Join-Path $PackageDir "kinputfilt-test.cer"
$SysDst = "$env:SystemRoot\System32\drivers\kinputfilt.sys"

if (-not (Test-Path $SysSrc)) { throw "Missing $SysSrc" }

# 1. Trust the dev test certificate in LocalMachine Root and TrustedPublisher
if (Test-Path $CerSrc) {
    Write-Host "Importing dev test certificate into LocalMachine\Root and TrustedPublisher..."
    & certutil.exe -addstore -f Root $CerSrc | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "certutil -addstore Root failed" }
    & certutil.exe -addstore -f TrustedPublisher $CerSrc | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "certutil -addstore TrustedPublisher failed" }
}

# 2. Copy driver binary and register kernel service
Write-Host "Copying kinputfilt.sys to $SysDst..."
Copy-Item $SysSrc $SysDst -Force

$svc = Get-Service -Name "kinputfilt" -ErrorAction SilentlyContinue
if (-not $svc) {
    Write-Host "Creating kernel service 'kinputfilt'..."
    & sc.exe create kinputfilt type= kernel start= demand error= normal binPath= "System32\drivers\kinputfilt.sys" DisplayName= "KMDF Keyboard & Mouse Input Filter"
    if ($LASTEXITCODE -ne 0) { throw "sc create failed" }
}

# 3. Insert 'kinputfilt' BEFORE kbdclass / mouclass in class UpperFilters
function Add-ClassUpperFilter {
    param(
        [string]$ClassGuid,
        [string]$BeforeDriver
    )
    $regPath = "HKLM:\SYSTEM\CurrentControlSet\Control\Class\$ClassGuid"
    $current = (Get-ItemProperty -Path $regPath -Name UpperFilters -ErrorAction SilentlyContinue).UpperFilters
    if (-not $current) { $current = @($BeforeDriver) }
    $list = [System.Collections.Generic.List[string]]::new()
    foreach ($item in $current) {
        if ($item -ne "kinputfilt") {
            if ($item -eq $BeforeDriver) {
                $list.Add("kinputfilt")
            }
            $list.Add($item)
        }
    }
    if (-not $list.Contains("kinputfilt")) {
        $list.Insert(0, "kinputfilt")
    }
    Set-ItemProperty -Path $regPath -Name UpperFilters -Type MultiString -Value $list.ToArray()
    Write-Host "Updated $ClassGuid UpperFilters -> $($list -join ', ')"
}

if (-not $MouseOnly) {
    Add-ClassUpperFilter -ClassGuid "{4d36e96b-e325-11ce-bfc1-08002be10318}" -BeforeDriver "kbdclass"
}
if (-not $KeyboardOnly) {
    Add-ClassUpperFilter -ClassGuid "{4d36e96f-e325-11ce-bfc1-08002be10318}" -BeforeDriver "mouclass"
}

Write-Host "kinputfilt installed. A reboot is required for the class filter to attach to input devices."
if ($Reboot) {
    Restart-Computer -Force
}
