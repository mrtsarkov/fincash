@echo off
rem ===========================================================================
rem  fincash - main launcher. Double-click this file.
rem  ASCII only on purpose: cmd.exe in a cp866 console mangles Russian text
rem  stored in batch files. All Russian text is printed by Python.
rem ===========================================================================
cd /d "%~dp0"
call "%~dp0_python.cmd"
if not defined PY goto nopython
if not defined DEPSOK (
  echo.
  echo   Note: dependencies are not installed for %PY%
  echo   PDF and XLSX statements may be skipped. To install them, run:
  echo     "%PY%" -m pip install -r requirements.txt
  echo.
)
"%PY%" -m fincash.cli menu
goto done

:nopython
echo.
echo   Python 3.11+ was not found on this computer.
echo   1) Install it from https://www.python.org/downloads/
echo      and tick "Add python.exe to PATH" during setup.
echo   2) Install dependencies: python -m pip install -r requirements.txt
echo   3) Then double-click this file again.
echo.
echo   (Inside DeepSeek Harness the bundled Python is tried automatically,
echo    but it may lack the libraries above - a system Python is preferred then.)
echo.
pause
exit /b 1

:done
if errorlevel 1 (
  echo.
  echo   Something went wrong. Copy the text above for diagnostics.
  pause
)
