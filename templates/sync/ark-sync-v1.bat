@echo off
setlocal
set "PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PS%" (
  echo BLOCKED: powershell not found
  exit /b 6
)
"%PS%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0ark-sync-v1.ps1" %*
exit /b %ERRORLEVEL%