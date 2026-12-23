[CmdletBinding()]
param([Parameter(Mandatory = $true)][string] $InstallRoot)

$ErrorActionPreference = 'Stop'
$install = (Resolve-Path -LiteralPath $InstallRoot).Path
$working = Join-Path $install 'data\apps\ok-nte\working'
if (!(Test-Path -LiteralPath (Join-Path $working 'main.py') -PathType Leaf)) {
    throw 'Select the OK-NTE v1.6.3 installation directory.'
}

$payload = Join-Path $PSScriptRoot 'payload'
$backup = Join-Path $install ('patch-backups\v1.6.3-optimized.1-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
$entries = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'patch-files.txt')
foreach ($file in $entries) {
    if ($file -notmatch '^(src|ok|ok_import|assets)/[a-zA-Z0-9_./-]+$' -or $file.Split('/') -contains '..') {
        throw "Invalid patch path $file"
    }
    if (!(Test-Path -LiteralPath (Join-Path $payload $file) -PathType Leaf)) {
        throw "Patch file is missing $file"
    }
}
foreach ($file in $entries) {
    $target = Join-Path $working $file
    if (Test-Path -LiteralPath $target -PathType Leaf) {
        $saved = Join-Path $backup $file
        New-Item -ItemType Directory -Path (Split-Path -Parent $saved) -Force | Out-Null
        Copy-Item -LiteralPath $target -Destination $saved
    }
}
foreach ($file in $entries) {
    $target = Join-Path $working $file
    New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $payload $file) -Destination $target -Force
}
Write-Host 'OK-NTE v1.6.3-optimized.1 patch installed.'
Write-Host "Backup $backup"
