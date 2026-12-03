param(
    [string] $Python = '',
    [string] $Blender = 'C:/Program Files/Blender Foundation/Blender 5.2/blender.exe'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path -LiteralPath $Blender -PathType Leaf)) {
    throw 'Use -Blender to select the installed Blender 5.2 executable.'
}
$Blender = (Resolve-Path -LiteralPath $Blender).Path
if (-not $Python) {
    $localPython = Join-Path $root '.venv/Scripts/python.exe'
    $Python = if (Test-Path -LiteralPath $localPython -PathType Leaf) { $localPython } else { 'python' }
}
$build = Join-Path (Join-Path $root '.build') ([Guid]::NewGuid().ToString('N'))
New-Item -Path $build -ItemType Directory -Force | Out-Null
Push-Location $root
try {
    & $Python -c 'import struct,sys; assert sys.platform == "win32" and struct.calcsize("P")==8 and sys.version_info >= (3,12)'
    if ($LASTEXITCODE) { throw 'Build requires Windows x64 Python 3.12 or newer.' }
    & $Python -m PyInstaller --noconfirm --distpath (Join-Path $build 'bundle') --workpath (Join-Path $build 'work') tools/manager.spec
    if ($LASTEXITCODE) { throw 'PyInstaller failed.' }
    $archive = & $Python tools/package_extension.py (Join-Path $build 'bundle/RenderRecoveryManager') $Blender
    if ($LASTEXITCODE) { throw 'Extension packaging failed.' }
    Write-Output $archive
    & $Blender --factory-startup --command extension validate $archive
    if ($LASTEXITCODE) { throw 'Blender extension validation failed.' }
} finally {
    Pop-Location
}
