[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateScript({ Test-Path -LiteralPath $_ -PathType Container })]
    [string]$CcRoot,

    [Parameter(Mandatory = $true)]
    [ValidateScript({ Test-Path -LiteralPath $_ -PathType Container })]
    [string]$ProjectRoot
)

$ErrorActionPreference = "Stop"
$resolvedCc = (Resolve-Path -LiteralPath $CcRoot).Path.TrimEnd('\')
$resolvedProject = (Resolve-Path -LiteralPath $ProjectRoot).Path.TrimEnd('\')
$programRoot = Join-Path $resolvedCc "project_files"
$expectedParent = (Resolve-Path -LiteralPath $programRoot).Path.TrimEnd('\')

if ((Split-Path -Parent $resolvedProject) -ne $expectedParent) {
    throw "ProjectRoot must be directly inside CcRoot\project_files. No folders will be moved or deleted."
}
foreach ($required in ("start_web.bat", "stop_web.bat")) {
    if (-not (Test-Path -LiteralPath (Join-Path $resolvedProject $required) -PathType Leaf)) {
        throw "ProjectRoot is missing $required. Entry point was not created."
    }
}

$downloadTarget = Join-Path $resolvedProject "download"
if (-not (Test-Path -LiteralPath $downloadTarget -PathType Container)) {
    New-Item -ItemType Directory -Path $downloadTarget | Out-Null
}

$utf8 = [System.Text.UTF8Encoding]::new($false)
$startLines = @(
    "@echo off",
    "setlocal",
    'set "SUBTITLE_FROM_CC_ENTRY=1"',
    'set "WORKBENCH_EXIT=1"',
    "if not exist `"%~dp0project_files\$([IO.Path]::GetFileName($resolvedProject))\start_web.bat`" goto :fail",
    "if not exist `"%~dp0project_files\$([IO.Path]::GetFileName($resolvedProject))\.runtime\tmp`" mkdir `"%~dp0project_files\$([IO.Path]::GetFileName($resolvedProject))\.runtime\tmp`"",
    "if not exist `"%~dp0project_files\$([IO.Path]::GetFileName($resolvedProject))\.runtime\tmp`" goto :fail",
    "set `"TEMP=%~dp0project_files\$([IO.Path]::GetFileName($resolvedProject))\.runtime\tmp`"",
    'set "TMP=%TEMP%"',
    "call `"%~dp0project_files\$([IO.Path]::GetFileName($resolvedProject))\start_web.bat`"",
    'set "WORKBENCH_EXIT=%errorlevel%"',
    'if "%WORKBENCH_EXIT%"=="0" exit /b 0',
    ':fail',
    'echo.',
    'echo Workbench did not start. Review the message above.',
    'echo Use this entry in cc, not an old test copy.',
    'echo If already running, finish or pause tasks before closing its start window.',
    'if not defined SUBTITLE_LAUNCH_NO_PAUSE pause',
    'exit /b %WORKBENCH_EXIT%'
)
$stopLines = @(
    "@echo off",
    "setlocal",
    "call `"%~dp0$([IO.Path]::GetFileName($resolvedProject))\stop_web.bat`""
)
[IO.File]::WriteAllText(
    (Join-Path $resolvedCc "start_workbench.bat"),
    ($startLines -join "`r`n") + "`r`n",
    $utf8
)
[IO.File]::WriteAllText(
    (Join-Path $programRoot "stop_workbench.bat"),
    ($stopLines -join "`r`n") + "`r`n",
    $utf8
)

$downloadLink = Join-Path $programRoot "downloads"
if (Test-Path -LiteralPath $downloadLink) {
    $existing = (Get-Item -LiteralPath $downloadLink -Force).Target
    if (-not $existing -or ([IO.Path]::GetFullPath([string]$existing) -ne [IO.Path]::GetFullPath($downloadTarget))) {
        throw "downloads exists but does not target the active download directory. It will not be replaced."
    }
} else {
    New-Item -ItemType Junction -Path $downloadLink -Target $downloadTarget | Out-Null
}

Write-Host "cc entry points created or repaired."
