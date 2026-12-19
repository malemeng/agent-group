$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$DistDir = Join-Path $Root 'dist'
$BuildDir = Join-Path $Root 'build'
$Spec = Join-Path $PSScriptRoot 'agent-group.spec'
$Version = (& $Py -c "import tomllib, pathlib; print(tomllib.loads(pathlib.Path(r'$Root\pyproject.toml').read_text(encoding='utf-8'))['project']['version'])").Trim()

Write-Host "Building agent-group v$Version..."
& $Py -m PyInstaller --noconfirm --clean --distpath $DistDir --workpath $BuildDir $Spec
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$BundleDir = Join-Path $DistDir 'AgentQQGroup'
Copy-Item -LiteralPath (Join-Path $Root 'README.md') -Destination $BundleDir -Force
Copy-Item -LiteralPath (Join-Path $Root 'web\avatars\ATTRIBUTION.md') -Destination $BundleDir -Force

Write-Host "Bundle ready at: $BundleDir"
