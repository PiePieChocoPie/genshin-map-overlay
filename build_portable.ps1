$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $dataPath = Join-Path $PSScriptRoot 'chest_data'
    python -m PyInstaller --noconfirm --onedir --windowed --name TeyvatOverlay `
        --add-data "${dataPath}:chest_data" --specpath build --workpath build/work chest_overlay.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed' }
    Set-Content dist/TeyvatOverlay/Settings.cmd -Encoding ascii -Value @(
        '@echo off'
        'start "" "%~dp0TeyvatOverlay.exe" --settings'
    )
    Copy-Item README.md dist/TeyvatOverlay/README.md
    Compress-Archive -Path dist/TeyvatOverlay -DestinationPath dist/TeyvatOverlay-Windows-x64.zip -Force
} finally {
    Pop-Location
}
