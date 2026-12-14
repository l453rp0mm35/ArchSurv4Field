@echo off
rem AS4Field for Windows: double-click to start. Keep this window open while you work.
cd /d "%~dp0"
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python 3 was not found. Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  pause
  exit /b 1
)
%PY% -c "import sys; sys.exit(sys.version_info < (3, 7))" || (
  echo Python 3.7 or newer was not found. Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  pause
  exit /b 1
)
%PY% -c "import serial" 2>nul || echo Note: pyserial is missing - Bluetooth and cable need it:  %PY% -m pip install pyserial
%PY% AS4Field.py %*
if errorlevel 1 pause
