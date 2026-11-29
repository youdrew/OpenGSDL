param([string]$Python = '')
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
if (-not $Python) { $Python = Join-Path $repoRoot '.venv/Scripts/python.exe' }
$Python = (Resolve-Path -LiteralPath $Python).Path
$oldPythonPath = $env:PYTHONPATH
$oldGridProfile = $env:OPENGSDL_GRID_PROFILE
$oldCorePath = $env:NEUROMAP_PYTHON
Push-Location $repoRoot
try {
    # A regular wheel installation makes missing packaged modules visible.
    & $Python -m pip install '.[test]'
    if ($LASTEXITCODE) { throw 'Package installation failed' }
    $env:PYTHONPATH = Join-Path $repoRoot 'src'
    $env:OPENGSDL_GRID_PROFILE = 'legacy_heightmap'
    & $Python -m unittest discover -s tests/upstream -v
    if ($LASTEXITCODE) { throw 'Upstream regression tests failed' }
    $env:NEUROMAP_PYTHON = Join-Path $repoRoot 'src'
    & $Python -m unittest discover -s conformance -v
    if ($LASTEXITCODE) { throw 'Conformance tests failed' }
    & $Python -m unittest discover -s examples/semantic-provider -v
    if ($LASTEXITCODE) { throw 'Semantic example tests failed' }
    & $Python -m unittest discover -s scripts -p 'test_*.py' -v
    if ($LASTEXITCODE) { throw 'Exporter tests failed' }
    Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    Remove-Item Env:OPENGSDL_GRID_PROFILE -ErrorAction SilentlyContinue
    & $Python -m unittest discover -s tests -p 'test_*.py' -v
    if ($LASTEXITCODE) { throw 'Installed package and provider tests failed' }
} finally {
    $env:PYTHONPATH = $oldPythonPath
    $env:OPENGSDL_GRID_PROFILE = $oldGridProfile
    $env:NEUROMAP_PYTHON = $oldCorePath
    Pop-Location
}
