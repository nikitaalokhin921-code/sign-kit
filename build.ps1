# Builds "Sign Kit.exe" and installs it like a normal program:
#   %LOCALAPPDATA%\Programs\Sign Kit\  (exe + go-ios + plumesign)
#   plus Desktop and Start menu shortcuts.
# Needs: python -m pip install -r requirements.txt
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$work = Join-Path $env:TEMP "signkit-build"
$dest = Join-Path $env:LOCALAPPDATA "Programs\Sign Kit"

Get-CimInstance Win32_Process -Filter "Name='Sign Kit.exe'" | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name "Sign Kit" --icon (Join-Path $here "signkit.ico") `
  --add-data "$(Join-Path $here 'signkit.png');." `
  --add-data "$(Join-Path $here 'signkit.ico');." `
  --distpath (Join-Path $work "dist") --workpath (Join-Path $work "build") --specpath $work `
  (Join-Path $here "ipa_installer.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

New-Item -ItemType Directory -Force $dest | Out-Null
Copy-Item (Join-Path $work "dist\Sign Kit.exe") $dest -Force
Copy-Item (Join-Path $here "go-ios") $dest -Recurse -Force
Copy-Item (Join-Path $here "plumesign") $dest -Recurse -Force

$exe = Join-Path $dest "Sign Kit.exe"
$shell = New-Object -ComObject WScript.Shell
$links = @(
  (Join-Path ([Environment]::GetFolderPath("Desktop")) "Sign Kit.lnk"),
  (Join-Path ([Environment]::GetFolderPath("Programs")) "Sign Kit.lnk")
)
foreach ($l in $links) {
  $s = $shell.CreateShortcut($l)
  $s.TargetPath = $exe
  $s.WorkingDirectory = $dest
  $s.IconLocation = "$exe,0"
  $s.Description = "Sign and install IPA files on your iPhone"
  $s.Save()
}
Write-Host "Installed: $exe"
