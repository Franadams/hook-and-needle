#!/bin/bash
# Double-click this file in Finder to start Hook & Needle.
# The first time, it sets up a private Python environment in .venv (about a minute).
cd "$(dirname "$0")" || exit 1
pause() { read -r -p "Press Return to close this window."; }
# On a new Mac, python3 is a placeholder until Apple's Command Line Developer Tools are installed.
if ! python3 -c 'import sys' >/dev/null 2>&1; then
  echo "Hook & Needle needs Python 3, which comes with Apple's Command Line Developer Tools."
  echo "If a window asked to install them, click Install and wait for it to finish."
  echo "Then double-click start.command again."
  pause; exit 1
fi
if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c "import anthropic" >/dev/null 2>&1; then
  echo "Setting up Hook & Needle for the first time (about a minute)..."
  python3 -m venv .venv \
    && .venv/bin/python -m pip install --quiet --upgrade pip \
    && .venv/bin/python -m pip install --quiet -r requirements.txt \
    || { echo "Setup didn't finish. Check your internet connection and try again."; pause; exit 1; }
fi
exec .venv/bin/python server.py --open
