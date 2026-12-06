$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$output = Join-Path $root 'var/desktop-native-release'
$work = Join-Path $root 'var/desktop-native-build'
$options = @('--noconfirm', '--onefile', '--windowed', '--name', 'Robot26',
             '--distpath', $output, '--workpath', $work, '--specpath', $work)
python -m PyInstaller @options (Join-Path $root 'desktop.py')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Get-Item (Join-Path $output 'Robot26.exe')
