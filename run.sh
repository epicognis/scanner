#!/usr/bin/env bash
# Launch the Pluto Spectrum Analyzer web UI on port 8800.
#   ./run.sh           use the ADALM-PLUTO (auto-detected on USB / 192.168.2.1)
#   ./run.sh --sim     use the built-in signal simulator (no hardware)
# Env: PORT (default 8800), PLUTO_URI (e.g. usb:1.3.5 or ip:192.168.2.1)
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

PORT="${PORT:-8800}"
[[ "${1:-}" == "--sim" ]] && export SA_SIM=1

# Check imports rather than .venv/bin/uvicorn: with --system-site-packages,
# pip skips packages the system already provides, so no script is created.
if ! .venv/bin/python -c "import fastapi, uvicorn, jinja2, numpy, scipy" 2>/dev/null; then
    echo "Creating virtualenv (.venv)…"
    # --system-site-packages lets the Pi use apt's prebuilt numpy/scipy/libiio
    python3 -m venv --system-site-packages .venv
    .venv/bin/pip install -q --upgrade pip
    .venv/bin/pip install -q -r requirements.txt
fi

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo "Pluto Spectrum Analyzer → http://${IP:-localhost}:${PORT}/"
exec .venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port "$PORT" --log-level info
