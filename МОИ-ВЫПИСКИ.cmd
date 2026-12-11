@echo off
rem fincash - full analysis of YOUR statements from data\raw, then open the report.
cd /d "%~dp0"
call "%~dp0_python.cmd"
if not defined PY goto nopython
if not defined DEPSOK (
  echo   Note: dependencies are missing - PDF/XLSX statements may be skipped.
  echo   Install: "%PY%" -m pip install -r requirements.txt
)
"%PY%" -m fincash.cli all --xlsx --open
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
