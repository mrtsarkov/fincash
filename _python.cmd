@echo off
rem ===========================================================================
rem  fincash - picks a Python interpreter for the .cmd launchers.
rem
rem  Sets PY     - full path (or "python") of a Python 3.11+ interpreter.
rem  Sets DEPSOK - 1 when that interpreter can import the required libraries
rem                (pypdf, openpyxl, dateutil).
rem
rem  Order: bundled DSH Python first, then system Python. The first interpreter
rem  that actually has the dependencies wins; if none has them, the first 3.11+
rem  is used and the launcher prints how to install them.
rem
rem  ASCII only: cmd.exe in a cp866 console mangles non-ASCII batch text.
rem ===========================================================================
set "PY="
set "DEPSOK="
set "DSHPY=%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
call :probe "%DSHPY%"
call :probe "python"
exit /b 0

:probe
if "%DEPSOK%"=="1" exit /b 0
set "CAND=%~1"
if not defined CAND exit /b 0
"%CAND%" -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
"%CAND%" -c "import pypdf, openpyxl, dateutil" >nul 2>nul
if errorlevel 1 (
  if not defined PY set "PY=%~1"
  exit /b 0
)
set "PY=%~1"
set "DEPSOK=1"
exit /b 0
