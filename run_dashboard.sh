#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"
DATA_DIR="$SCRIPT_DIR/data"
PORT="${FRIDAY_DASHBOARD_PORT:-8501}"

if [ ! -d "$VENV_DIR" ]; then
  echo "Creating virtual environment in $VENV_DIR..."
  python3 -m venv "$VENV_DIR"
  "$VENV_DIR/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"
fi

echo "Pulling Friday metrics and chat trajectories..."
"$VENV_DIR/bin/python" "$SCRIPT_DIR/pull_data.py" --dest "$DATA_DIR"

echo "Launching Streamlit dashboard on port $PORT..."
export FRIDAY_METRICS_DIRS="$DATA_DIR"
exec "$VENV_DIR/bin/streamlit" run "$SCRIPT_DIR/app.py" --server.port "$PORT"
