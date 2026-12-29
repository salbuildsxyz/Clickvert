param([string]$Compiler = "ISCC.exe")
$ErrorActionPreference = "Stop"
Push-Location "$PSScriptRoot\.."
$previous = $env:PYTHONPATH
try {
    $env:PYTHONPATH = "src"
    New-Item -ItemType Directory -Force build | Out-Null
    python packaging/icon.py
    if ($LASTEXITCODE) { throw "Icon generation failed" }
    python -m PyInstaller --noconfirm --onefile --windowed --name Clickvert --paths src --specpath build --version-file "$PWD\packaging\version.txt" --icon "$PWD\build\clickvert.ico" packaging/launcher.py
    if ($LASTEXITCODE) { throw "Application build failed" }
    python packaging/notices.py
    if ($LASTEXITCODE) { throw "Notice generation failed" }
    & $Compiler packaging/setup.iss
    if ($LASTEXITCODE) { throw "Installer build failed" }
    Get-Item dist/Clickvert.exe, dist/Clickvert-Setup-1.0.0-x64.exe, dist/NOTICES.txt | Get-FileHash -Algorithm SHA256 |
        ForEach-Object { "$($_.Hash.ToLower())  $(Split-Path $_.Path -Leaf)" } |
        Set-Content dist/SHA256SUMS.txt -Encoding ascii
} finally {
    $env:PYTHONPATH = $previous
    Pop-Location
}
