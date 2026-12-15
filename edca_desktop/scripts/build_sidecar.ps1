$ErrorActionPreference = "Stop"
python -m pip install --upgrade pip pyinstaller numpy
pyinstaller --onefile --noconsole --name "edca-bridge-x86_64-pc-windows-msvc" --add-data "core\EDCA-Memory-Curator.md;core" --paths "." --paths "..\edca_v08" --paths "..\edca_v08_m1_2" --paths "..\edca_v08_m1_3" core\bridge_cli.py
New-Item -ItemType Directory -Force -Path "src-tauri\binaries" | Out-Null
Copy-Item -Force "dist\edca-bridge-x86_64-pc-windows-msvc.exe" "src-tauri\binaries\edca-bridge-x86_64-pc-windows-msvc.exe"
