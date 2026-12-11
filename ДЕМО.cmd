@echo off
rem fincash - demo run on synthetic statements of 3 banks. Double-click to run.
cd /d "%~dp0"
call "%~dp0_python.cmd"
if not defined PY goto nopython
if not defined DEPSOK (
  echo   Note: dependencies are missing - PDF/XLSX parts may be skipped.
  echo   Install: "%PY%" -m pip install -r requirements.txt
)
"%PY%" -m fincash.cli demo --reset --open
goto done

:nopython
echo   Python 3.11+ not found. See https://www.python.org/downloads/ (tick "Add to PATH").
echo   Then: python -m pip install -r requirements.txt
pause
exit /b 1

:done
if errorlevel 1 (
  echo.
  echo   Something went wrong. Copy the text above for diagnostics.
  pause
)
