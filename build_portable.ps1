$ErrorActionPreference = 'Stop'
$metsDist = Join-Path $PSScriptRoot 'dist'
$metsBuild = Join-Path $PSScriptRoot 'build'
$metsArguments = @(
    '--noconfirm', '--onefile', '--name', 'METS',
    '--distpath', $metsDist, '--workpath', $metsBuild, '--specpath', $metsBuild,
    '--paths', $PSScriptRoot, '--collect-submodules', 'marine_simulator.modules'
)
foreach ($metsDirectory in @('web_ui', 'labs', 'exams')) {
    $metsPath = Join-Path $PSScriptRoot $metsDirectory
    $metsArguments += @('--add-data', "${metsPath}:${metsDirectory}")
}
$metsArguments += (Join-Path $PSScriptRoot 'run_simulator.py')
python -m PyInstaller @metsArguments
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'START_METS_PORTABLE.bat') -Destination $metsDist
