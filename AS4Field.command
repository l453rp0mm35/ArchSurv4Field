#!/bin/bash
# AS4Field for macOS: double-click to start.
# The first time, macOS may refuse to open it: right-click it, choose Open,
# then Open again. Keep this Terminal window open while you work.
cd "$(dirname "$0")" || exit 1
PY=""
for c in python3 /usr/local/bin/python3 /opt/homebrew/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 7))' 2>/dev/null; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "Python 3 was not found. Install it from https://www.python.org/downloads/ and start again."
  read -r -p "Press Enter to close." _
  exit 1
fi
if ! "$PY" -c 'import serial' 2>/dev/null; then
  echo "Note: pyserial is missing - Bluetooth and cable need it:  $PY -m pip install pyserial"
fi
"$PY" AS4Field.py "$@"
status=$?
if [ $status -ne 0 ]; then read -r -p "AS4Field stopped with an error. Press Enter to close." _; fi
exit $status
