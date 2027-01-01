@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "SUBTITLE_PROJECT_MARKER=%~dp0."
echo Stopping this subtitle console...
powershell -NoProfile -NonInteractive -Command ^
  "$ErrorActionPreference='Stop'; $marker=$env:SUBTITLE_PROJECT_MARKER; $quote=[char]34; $suffix='-m web.launcher --project-root '+$quote+$marker+$quote;" ^
  "$all=@(Get-CimInstance Win32_Process); $roots=@($all | Where-Object { $_.Name -in @('python.exe','pythonw.exe') -and ([string]$_.CommandLine).TrimEnd().EndsWith(' '+$suffix,[StringComparison]::OrdinalIgnoreCase) });" ^
  "if(!$roots.Count){ Write-Host 'No launcher from this folder found.'; exit 3 };" ^
  "$names=@('python.exe','pythonw.exe','ffmpeg.exe','ffprobe.exe','yt-dlp.exe','deno.exe'); $seen=@{};" ^
  "function Stop-WorkbenchWorker($item){ $idKey=[string]$item.ProcessId; if($seen[$idKey]){return}; $seen[$idKey]=$true;" ^
  "$live=Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue; if($live -and !$live.HasExited){ if([math]::Abs(($live.StartTime-$item.CreationDate).TotalMilliseconds) -gt 1){throw 'Process identity changed'}; $live.Kill(); if(!$live.WaitForExit(5000)){throw 'Worker still active'}; Write-Host ('Stopped PID '+$idKey) };" ^
  "foreach($child in $all){ if($child.ParentProcessId -eq $item.ProcessId -and $child.CreationDate -ge $item.CreationDate -and $child.Name -in $names){ Stop-WorkbenchWorker $child } } };" ^
  "foreach($root in $roots){ Stop-WorkbenchWorker $root }"
set "STOP_CODE=%errorlevel%"
if "%STOP_CODE%"=="0" (echo Server stopped.) else (echo Check whether this workbench is still running.)
if not defined SUBTITLE_LAUNCH_NO_PAUSE pause
exit /b %STOP_CODE%
