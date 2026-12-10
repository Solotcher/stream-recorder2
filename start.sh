#!/bin/bash
# Stream Recorder2 — Quick start script (Linux)
set -e

cd "$(dirname "$0")"

# Check for virtual environment
if [ -d ".venv" ]; then
    source .venv/bin/activate
fi

# Check requirements
pip install -q -r requirements.txt 2>/dev/null || true

# Create data dir if not exists
mkdir -p data output

# Start server
echo "Starting Stream Recorder2 on http://0.0.0.0:8000"
uvicorn app.main:app --host 0.0.0.0 --port 8000
