@echo off
rem fincash runner: run.cmd <command> - same as python -m fincash.cli <command>.
rem ASCII only on purpose: cmd.exe in a cp866 console mangles non-ASCII batch text.
cd /d "%~dp0"
call "%~dp0_python.cmd"
if not defined PY (
  echo   Python 3.11+ not found. See https://www.python.org/downloads/
  exit /b 1
)
"%PY%" -m fincash.cli %*
