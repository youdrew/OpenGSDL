param(
    [Parameter(Mandatory = $true)][string]$EngineRoot,
    [Parameter(Mandatory = $true)][string]$PluginPackage,
    [string]$Python = '',
    [ValidateSet('d3d11', 'd3d12')][string]$Rhi = 'd3d11'
)
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
$enginePath = (Resolve-Path -LiteralPath $EngineRoot).Path
$packagePath = (Resolve-Path -LiteralPath $PluginPackage).Path
if (-not (Test-Path -LiteralPath (Join-Path $packagePath 'NeuroMap.uplugin'))) { throw 'Packaged NeuroMap plugin required' }
if (-not $Python) { $Python = Join-Path $repoRoot '.venv/Scripts/python.exe' }
$Python = (Resolve-Path -LiteralPath $Python).Path
$runRoot = Join-Path $repoRoot ('artifacts/gpu-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path (Join-Path $runRoot 'Plugins'),(Join-Path $runRoot 'Config') -Force | Out-Null
Copy-Item -LiteralPath $packagePath -Destination (Join-Path $runRoot 'Plugins/NeuroMap') -Recurse
$projectFile = Join-Path $runRoot 'OpenGSDLRenderTest.uproject'
@{FileVersion=3; Plugins=@(@{Name='NeuroMap';Enabled=$true},@{Name='PythonScriptPlugin';Enabled=$true})} |
    ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $projectFile -Encoding utf8
$startup = (Join-Path $repoRoot 'examples/unreal-smoke/build_scene.py').Replace('\','/')
@('[/Script/PythonScriptPlugin.PythonScriptPluginSettings]',('+StartupScripts="'+$startup+'"'),
  '', '[/Script/Engine.RendererSettings]', 'r.DefaultFeature.AutoExposure=False', 'r.DefaultFeature.MotionBlur=False') |
    Set-Content -LiteralPath (Join-Path $runRoot 'Config/DefaultEngine.ini') -Encoding utf8
$editorArgs = @(('"'+$projectFile+'"'), '-unattended','-nosplash','-nosound','-nop4',('-'+$Rhi),
                '-RenderOffscreen','-windowed','-ResX=1280','-ResY=900',
                ('-abslog="'+(Join-Path $runRoot 'editor.log')+'"'))
$editor = Start-Process -FilePath (Join-Path $enginePath 'Engine/Binaries/Win64/UnrealEditor.exe') -ArgumentList $editorArgs -WindowStyle Hidden -PassThru
try {
    $deadline = (Get-Date).AddMinutes(4)
    while (-not (Test-Path -LiteralPath (Join-Path $runRoot 'scene-ready.json'))) {
        if ($editor.HasExited) { throw "Editor exited; inspect $runRoot/editor.log" }
        if (Test-Path -LiteralPath (Join-Path $runRoot 'scene-error.txt')) { throw (Get-Content -LiteralPath (Join-Path $runRoot 'scene-error.txt') -Raw) }
        if ((Get-Date) -gt $deadline) { throw "Scene setup timed out; inspect $runRoot/editor.log" }
        Start-Sleep -Seconds 1
    }
    & $Python (Join-Path $repoRoot 'scripts/test_unreal_capture.py') $runRoot --output (Join-Path $runRoot 'results')
    if ($LASTEXITCODE) { throw "GPU integration test failed; evidence: $runRoot/results" }
    Write-Output "GPU integration passed; evidence: $runRoot/results/report.json"
} finally {
    New-Item -ItemType File -Path (Join-Path $runRoot 'stop-test') -Force | Out-Null
    if (-not $editor.WaitForExit(30000)) { Write-Warning "Test editor is still shutting down (PID $($editor.Id))" }
}
