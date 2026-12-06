@echo off
rem SPDX-License-Identifier: GPL-3.0-only
setlocal
cd /d "%~dp0"
if not defined MESH_DASHBOARD_PORT set "MESH_DASHBOARD_PORT=8765"
set "DASH_URL=http://127.0.0.1:%MESH_DASHBOARD_PORT%"
set "DASH_PY=%~dp0runtime\python.exe"

call :ready
if not errorlevel 1 goto open
if not exist "%DASH_PY%" goto missing_runtime

start "" /min "%DASH_PY%" "%~dp0dashboard_launcher.py"
for /L %%i in (1,1,15) do (
  call :ready
  if not errorlevel 1 goto open
  ping.exe -n 2 127.0.0.1 >nul
)
echo The dashboard could not start on %DASH_URL%.
echo Close any other service using this port, then reopen the dashboard.
goto failed

:missing_runtime
echo The bundled runtime is missing. Extract the entire ZIP, then run this file from the extracted folder.
:failed
if /i not "%~1"=="--no-browser" pause
exit /b 1

:open
if /i "%~1"=="--no-browser" exit /b 0
rem The launcher prints the address with this PC's access key, so the browser signs in.
set "OPEN_URL="
if exist "%DASH_PY%" for /f "usebackq delims=" %%u in (`""%DASH_PY%" "%~dp0dashboard_launcher.py" --print-url"`) do set "OPEN_URL=%%u"
if not defined OPEN_URL set "OPEN_URL=%DASH_URL%/"
start "" "%OPEN_URL%"
exit /b 0

:ready
curl.exe -fsS --max-time 1 "%DASH_URL%/api/health" 2>nul | findstr.exe /l /x /c:"Mesh Radio Dashboard" >nul
exit /b %errorlevel%
