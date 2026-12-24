@echo off
setlocal
title AnalogCoSim Platform Launcher
cd /d "%~dp0"
set "PYTHONUTF8=1"

set "PY_EXE="
set "PY_ARGS="

where python >nul 2>nul
if errorlevel 1 goto :TRY_PY_LAUNCHER
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if errorlevel 1 goto :TRY_PY_LAUNCHER
set "PY_EXE=python"
goto :FOUND_PY

:TRY_PY_LAUNCHER
where py >nul 2>nul
if errorlevel 1 goto :TRY_LOCAL_CODEX
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if errorlevel 1 goto :TRY_LOCAL_CODEX
set "PY_EXE=py"
set "PY_ARGS=-3"
goto :FOUND_PY

:TRY_LOCAL_CODEX
if not exist "%USERPROFILE%\Documents\Codex\Python314\python.exe" goto :NO_PY
set "PY_EXE=%USERPROFILE%\Documents\Codex\Python314\python.exe"
goto :FOUND_PY

:NO_PY
echo [ERROR] Python 3.8+ was not found on this PC.
echo Please install Python 3 from https://www.python.org/downloads/
echo Tip: You can still double-click docs\demo_snapshot.html for offline viewing!
if /i not "%~1"=="--nopause" if /i not "%~1"=="--check-only" pause
exit /b 1

:FOUND_PY
if /i "%~1"=="--check-only" goto :CHECK_ONLY

echo ========================================================================
echo   AnalogCoSim Control Plane Starting...
echo   - Automatically refreshes any stale acs_server.py/colayout_server.py on 8765
echo   - Opens your browser to http://127.0.0.1:8765
echo   - Close this window anytime to stop the local server safely
echo ========================================================================
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $_.OwningProcess) -ErrorAction SilentlyContinue; if ($p -and ($p.CommandLine -like '*acs_server.py*' -or $p.CommandLine -like '*colayout_server.py*')) { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue } }" >nul 2>nul
timeout /t 1 /nobreak >nul
if defined PY_ARGS goto :RUN_WITH_ARGS
"%PY_EXE%" backend\acs_server.py --host 127.0.0.1 --port 8765 --auto-port --auto-open
goto :AFTER_RUN

:RUN_WITH_ARGS
"%PY_EXE%" %PY_ARGS% backend\acs_server.py --host 127.0.0.1 --port 8765 --auto-port --auto-open

:AFTER_RUN
set "RC=%errorlevel%"
if not "%RC%"=="0" echo [ERROR] AnalogCoSim exited with code %RC%.
if /i not "%~1"=="--nopause" pause
exit /b %RC%

:CHECK_ONLY
echo [OK] Detected Python: %PY_EXE% %PY_ARGS%
if not exist "backend\acs_server.py" goto :MISSING_BACKEND
echo [OK] Verified backend\acs_server.py exists.
exit /b 0

:MISSING_BACKEND
echo [ERROR] backend\acs_server.py not found in %cd%
exit /b 1
