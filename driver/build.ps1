<#
.SYNOPSIS
    Compiles, packages (.cat), and test-signs kinputfilt.sys (x64 KMDF 1.15).
#>
[CmdletBinding()]
param(
    [ValidateSet("Debug", "Release")]
    [string]$Configuration = "Release",
    [string]$KmdfVersion = "1.15"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$DriverDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$OutDir    = Join-Path $DriverDir "build\$Configuration\x64"
$CertDir   = Join-Path $DriverDir "certs"

New-Item -ItemType Directory -Force -Path $OutDir, $CertDir | Out-Null

# Locate Visual Studio Build Tools / MSVC x64 compiler
$VsWhere = "C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe"
if (-not (Test-Path $VsWhere)) {
    throw "vswhere.exe not found. Please install Visual Studio 2022 Build Tools."
}
$VsPath = & $VsWhere -products * -latest -property installationPath
$MsvcDir = Get-ChildItem (Join-Path $VsPath "VC\Tools\MSVC") | Sort-Object Name -Descending | Select-Object -First 1
if (-not $MsvcDir) {
    throw "MSVC toolset not found under $VsPath\VC\Tools\MSVC"
}
$ClExe   = Join-Path $MsvcDir.FullName "bin\Hostx64\x64\cl.exe"
$LinkExe = Join-Path $MsvcDir.FullName "bin\Hostx64\x64\link.exe"

# Locate WDK (km headers) and SDK (shared headers)
$KitsRoot = "C:\Program Files (x86)\Windows Kits\10"
$WdkVer = (Get-ChildItem (Join-Path $KitsRoot "Include") |
    Where-Object { Test-Path (Join-Path $_.FullName "km\ntddk.h") } |
    Sort-Object Name -Descending |
    Select-Object -First 1).Name
if (-not $WdkVer) {
    throw "WDK kernel headers (km\ntddk.h) not found under $KitsRoot\Include"
}

$SharedVer = (Get-ChildItem (Join-Path $KitsRoot "Include") |
    Where-Object { Test-Path (Join-Path $_.FullName "shared\ntddkbd.h") } |
    Sort-Object Name -Descending |
    Select-Object -First 1).Name
if (-not $SharedVer) {
    throw "Windows SDK shared headers (shared\ntddkbd.h) not found under $KitsRoot\Include"
}

$Inf2Cat  = Join-Path $KitsRoot "bin\$WdkVer\x86\inf2cat.exe"
$StampInf = Join-Path $KitsRoot "bin\$WdkVer\x64\stampinf.exe"
$SignTool = Join-Path $KitsRoot "bin\$WdkVer\x64\signtool.exe"
if (-not (Test-Path $SignTool)) {
    $SignTool = Join-Path $KitsRoot "bin\$SharedVer\x64\signtool.exe"
}

Write-Host "Using MSVC $($MsvcDir.Name), WDK $WdkVer, SDK shared $SharedVer, KMDF $KmdfVersion"

$Includes = @(
    $DriverDir
    (Join-Path $KitsRoot "Include\$WdkVer\km")
    (Join-Path $KitsRoot "Include\$WdkVer\km\crt")
    (Join-Path $KitsRoot "Include\$WdkVer\shared")
    (Join-Path $KitsRoot "Include\$SharedVer\shared")
    (Join-Path $KitsRoot "Include\wdf\kmdf\$KmdfVersion")
) | Where-Object { Test-Path $_ }

$LibPaths = @(
    (Join-Path $KitsRoot "Lib\$WdkVer\km\x64")
    (Join-Path $KitsRoot "Lib\wdf\kmdf\x64\$KmdfVersion")
    (Join-Path $MsvcDir.FullName "lib\x64")
)

$SrcFile = Join-Path $DriverDir "driver.c"
$ObjFile = Join-Path $OutDir "driver.obj"
$SysFile = Join-Path $OutDir "kinputfilt.sys"
$PdbFile = Join-Path $OutDir "kinputfilt.pdb"
$InfFile = Join-Path $OutDir "kinputfilt.inf"
$CatFile = Join-Path $OutDir "kinputfilt.cat"

# Compile kernel driver C source
$ClArgs = @(
    "/nologo"
    "/c"
    "/kernel"
    "/W4"
    "/WX"
    "/wd4324"
    "/GS"
    "/Zl"
    "/Zp8"
    "/Gy"
    "/Zi"
    "/D_AMD64_"
    "/DAMD64"
    "/D_WIN64"
    "/DPOOL_NX_OPTIN=1"
    "/DNTDDI_VERSION=0x0A000000"
    "/D_WIN32_WINNT=0x0A00"
    "/DWINVER=0x0A00"
    "/DWINNT=1"
    "/Fo$ObjFile"
    "/Fd$OutDir\vc.pdb"
)
if ($Configuration -eq "Debug") {
    $ClArgs += @("/Od", "/DDBG=1")
} else {
    $ClArgs += @("/O2", "/DDBG=0")
}
foreach ($inc in $Includes) {
    $ClArgs += "/I$inc"
}
$ClArgs += $SrcFile

Write-Host "Compiling driver.c..."
& $ClExe @ClArgs
if ($LASTEXITCODE -ne 0) { throw "cl.exe failed with exit code $LASTEXITCODE" }

# Link kinputfilt.sys (KMDF entry stub -> FxDriverEntry -> DriverEntry)
$LinkArgs = @(
    "/nologo"
    "/DRIVER"
    "/KERNEL"
    "/SUBSYSTEM:NATIVE,10.00"
    "/ENTRY:FxDriverEntry"
    "/INTEGRITYCHECK"
    "/DYNAMICBASE"
    "/NXCOMPAT"
    "/NODEFAULTLIB"
    "/DEBUG"
    "/OPT:REF"
    "/OPT:ICF"
    "/PDB:$PdbFile"
    "/OUT:$SysFile"
)
foreach ($lp in $LibPaths) {
    $LinkArgs += "/LIBPATH:$lp"
}
$LinkArgs += @(
    $ObjFile
    "wdfdriverentry.lib"
    "wdfldr.lib"
    "ntoskrnl.lib"
    "hal.lib"
    "wdmsec.lib"
    "BufferOverflowFastFailK.lib"
)

Write-Host "Linking kinputfilt.sys..."
& $LinkExe @LinkArgs
if ($LASTEXITCODE -ne 0) { throw "link.exe failed with exit code $LASTEXITCODE" }

# Copy & stamp INF
Copy-Item (Join-Path $DriverDir "kinputfilt.inf") $InfFile -Force
if (Test-Path $StampInf) {
    Write-Host "Stamping INF..."
    $utcDate = (Get-Date).ToUniversalTime().ToString("MM/dd/yyyy")
    & $StampInf -f $InfFile -a amd64 -k "$KmdfVersion" -d $utcDate -v "*"
    if ($LASTEXITCODE -ne 0) { throw "stampinf.exe failed with exit code $LASTEXITCODE" }
}

# Generate catalog file (.cat)
Write-Host "Generating catalog with inf2cat..."
& $Inf2Cat /driver:"$OutDir" /os:10_VB_X64 /verbose
if ($LASTEXITCODE -ne 0) { throw "inf2cat.exe failed with exit code $LASTEXITCODE" }

# Create or reuse local development test certificate (for VM testsigning mode only)
$CerFile = Join-Path $CertDir "kinputfilt-test.cer"
$PfxFile = Join-Path $CertDir "kinputfilt-test.pfx"
$CertThumb = $null

$ExistingCert = Get-ChildItem Cert:\CurrentUser\My |
    Where-Object { $_.Subject -eq "CN=KInputFilt Dev Test" -and $_.HasPrivateKey } |
    Sort-Object NotAfter -Descending |
    Select-Object -First 1

if (-not $ExistingCert) {
    Write-Host "Creating self-signed dev test certificate in CurrentUser\My..."
    $ExistingCert = New-SelfSignedCertificate `
        -Type CodeSigningCert `
        -Subject "CN=KInputFilt Dev Test" `
        -CertStoreLocation "Cert:\CurrentUser\My" `
        -HashAlgorithm SHA256 `
        -KeyLength 2048 `
        -NotAfter (Get-Date).AddYears(5)
}
$CertThumb = $ExistingCert.Thumbprint
Export-Certificate -Cert $ExistingCert -FilePath $CerFile -Force | Out-Null
Copy-Item $CerFile (Join-Path $OutDir "kinputfilt-test.cer") -Force

# Test-sign .sys and .cat
Write-Host "Test-signing kinputfilt.sys and kinputfilt.cat..."
& $SignTool sign /v /fd SHA256 /s My /sha1 $CertThumb "$SysFile" "$CatFile"
if ($LASTEXITCODE -ne 0) { throw "signtool.exe failed with exit code $LASTEXITCODE" }

Write-Host ""
Write-Host "Build succeeded!"
Write-Host "  Driver : $SysFile"
Write-Host "  INF    : $InfFile"
Write-Host "  CAT    : $CatFile"
Write-Host "  Cert   : $(Join-Path $OutDir 'kinputfilt-test.cer')"
