# Builds "Phone Transfer.exe" next to this script. Needs Python 3.8+.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) { python -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install --quiet --disable-pip-version-check pyinstaller tkinterdnd2
if ($LASTEXITCODE) { throw "Could not install the build tools" }
& .\.venv\Scripts\pyinstaller.exe --noconfirm --log-level WARN --onefile --windowed `
    --name "Phone Transfer" --distpath . --workpath build --specpath build phone_transfer.py
if ($LASTEXITCODE) { throw "Build failed" }
"Built: $PSScriptRoot\Phone Transfer.exe"
