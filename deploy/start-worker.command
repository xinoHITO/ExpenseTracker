#!/bin/bash
# Double-click to start the worker in a Terminal window (macOS). Close the window or press
# Ctrl+C to stop it. To start it at login: System Settings > General > Login Items > add this file.
# First time only: chmod +x deploy/start-worker.command
cd "$(dirname "$0")/.." || exit 1
open -a Ollama 2>/dev/null   # make sure the Ollama app is running (ignored if you use brew services)
. .venv/bin/activate
exec expense-worker
