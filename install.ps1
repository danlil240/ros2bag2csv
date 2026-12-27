# Installs ros2bag2csv for this user on Windows, without admin rights. Run it again to update.
#
#   powershell -ExecutionPolicy Bypass -File install.ps1               the command, the app and the skill for AI agents
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall    removes all of it
#
# This part only looks for Python. The work is done by install_windows.py.
param([switch]$Uninstall)

# The Python of the Microsoft Store is left out: Windows keeps what it writes to AppData and the registry in a private place.
$found = @(foreach ($root in 'HKCU:\Software\Python', 'HKLM:\Software\Python', 'HKLM:\Software\WOW6432Node\Python') {
    Get-ChildItem "$root\*\*\InstallPath" -ErrorAction SilentlyContinue | ForEach-Object {
        $path = $_.GetValue('ExecutablePath')
        if (-not $path -and $_.GetValue('')) { $path = Join-Path $_.GetValue('') 'python.exe' }
        $path
    }
})
$found += @(Get-Command python, python3 -CommandType Application -All -ErrorAction SilentlyContinue | ForEach-Object { $_.Source })

$best = $null
$bestVersion = [version]'3.8'
$store = $false
foreach ($path in $found | Where-Object { $_ } | Select-Object -Unique) {
    if ($path -like '*\WindowsApps\*') { $store = $true; continue }
    if (-not (Test-Path -LiteralPath $path)) { continue }
    try { $version = [version](& $path -I -c 'import sys, venv; print(*sys.version_info[:3], sep=chr(46))' 2>$null) } catch { continue }
    if ($version -gt $bestVersion -or (-not $best -and $version -eq $bestVersion)) { $best = $path; $bestVersion = $version }
}
if (-not $best) {
    Write-Host 'install.ps1: Python 3.8 or newer is needed. Get it from https://www.python.org/downloads/ or with:  winget install Python.Python.3.14'
    if ($store) { Write-Host 'The Python from the Microsoft Store cannot be used for this.' }
    exit 1
}
$options = @()
if ($Uninstall) { $options += '--uninstall' }
& $best -I (Join-Path $PSScriptRoot 'install_windows.py') @options
exit $LASTEXITCODE
