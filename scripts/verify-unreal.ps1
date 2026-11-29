param([Parameter(Mandatory = $true)][string]$EngineRoot)
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
$enginePath = (Resolve-Path -LiteralPath $EngineRoot).Path
$runRoot = Join-Path $repoRoot ('artifacts/ue-' + [guid]::NewGuid().ToString('N'))
$packageRoot = Join-Path $runRoot 'package'
$hostRoot = Join-Path $runRoot 'host'
$pluginRoot = Join-Path $hostRoot 'Plugins/NeuroMap'
$descriptor = Join-Path $repoRoot 'adapters/unreal/NeuroMap/NeuroMap.uplugin'
& (Join-Path $enginePath 'Engine/Build/BatchFiles/RunUAT.bat') BuildPlugin "-Plugin=$descriptor" "-Package=$packageRoot" -TargetPlatforms=Win64
if ($LASTEXITCODE) { throw 'Independent UE plugin build failed' }
New-Item -ItemType Directory -Force -Path (Split-Path $pluginRoot -Parent) | Out-Null
Copy-Item -LiteralPath $packageRoot -Destination $pluginRoot -Recurse
$projectFile = Join-Path $hostRoot 'OpenGSDLTest.uproject'
'{"FileVersion":3,"Plugins":[{"Name":"NeuroMap","Enabled":true}]}' | Set-Content -LiteralPath $projectFile -Encoding utf8
$reportRoot = Join-Path $runRoot 'report'
& (Join-Path $enginePath 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe') $projectFile -unattended -NullRHI -nosound -nop4 '-ExecCmds=Automation RunTests NeuroMap' '-TestExit=Automation Test Queue Empty' "-ReportExportPath=$reportRoot" -stdout
if ($LASTEXITCODE) { throw 'UE automation process failed' }
$report = Get-Content -LiteralPath (Join-Path $reportRoot 'index.json') -Raw | ConvertFrom-Json
if ($report.failed -ne 0 -or $report.notRun -ne 0 -or ($report.succeeded + $report.succeededWithWarnings) -lt 7) {
    throw 'UE automation report did not pass all seven tests'
}
Write-Output "Independent UE build and native tests passed. Report: $reportRoot"
