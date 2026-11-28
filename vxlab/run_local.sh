#!/usr/bin/env bash
# Local launcher for environments without Docker.
# Installs Flask into ./.pylibs (no system-wide changes) and starts the app.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .pylibs ] || [ ! -d .pylibs/flask ]; then
  python3 -m pip install --target .pylibs -r requirements.txt \
    || { echo "pip 不可用；可先执行: python3 <(curl -s https://bootstrap.pypa.io/get-pip.py) --target .pylibs" >&2; exit 1; }
fi

export PYTHONPATH=".pylibs:app${PYTHONPATH:+:$PYTHONPATH}"
export PORT="${PORT:-8000}"
echo "Serving on http://localhost:${PORT}"
exec python3 app/app.py
