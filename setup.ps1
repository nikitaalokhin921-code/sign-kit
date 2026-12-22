# Downloads go-ios (open-source iOS device tool, github.com/danielpaulus/go-ios)
# into .\go-ios\ next to this script.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$dest = Join-Path $here "go-ios"

Write-Host "Looking up the latest go-ios release..."
$rel = Invoke-RestMethod "https://api.github.com/repos/danielpaulus/go-ios/releases/latest" -Headers @{ "User-Agent" = "iphone-control-setup" }
$asset = $rel.assets | Where-Object { $_.name -match "win" -and $_.name -match "\.zip$" } | Select-Object -First 1
if (-not $asset) { throw "No Windows build found in release $($rel.tag_name)" }

$zip = Join-Path $env:TEMP $asset.name
Write-Host "Downloading $($asset.name) ($([math]::Round($asset.size/1MB,1)) MB) from $($rel.tag_name)..."
Invoke-WebRequest $asset.browser_download_url -OutFile $zip
if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
Expand-Archive $zip -DestinationPath $dest
Remove-Item $zip

$exe = Get-ChildItem $dest -Recurse -Filter "ios.exe" | Select-Object -First 1
if (-not $exe) { throw "ios.exe not found in the download" }
if ($exe.DirectoryName -ne $dest) { Copy-Item $exe.FullName (Join-Path $dest "ios.exe") }
Write-Host "go-ios installed: $dest\ios.exe"
& (Join-Path $dest "ios.exe") version

# plumesign (Impactor CLI, github.com/claration/Impactor): signs IPAs with your Apple ID.
Write-Host "Looking up the latest Impactor release..."
$rel = Invoke-RestMethod "https://api.github.com/repos/claration/Impactor/releases/latest" -Headers @{ "User-Agent" = "ipa-installer-setup" }
$asset = $rel.assets | Where-Object { $_.name -eq "plumesign-windows-x86_64.exe" } | Select-Object -First 1
if (-not $asset) { throw "plumesign for Windows not found in release $($rel.tag_name)" }
$pdir = Join-Path $here "plumesign"
New-Item -ItemType Directory -Force $pdir | Out-Null
Write-Host "Downloading $($asset.name) ($([math]::Round($asset.size/1MB,1)) MB) from $($rel.tag_name)..."
Invoke-WebRequest $asset.browser_download_url -OutFile (Join-Path $pdir "plumesign.exe")
& (Join-Path $pdir "plumesign.exe") --version
