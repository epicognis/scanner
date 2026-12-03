#!/usr/bin/env bash
# Copy this project to the Pi and run setup there.
#   ./deploy.sh                 # pi@192.168.1.172
#   PI=user@host ./deploy.sh
# Requires SSH access to the Pi (ssh-copy-id recommended).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
PI="${PI:-pi@192.168.1.172}"
DEST="${DEST:-pluto-sa}"

tar czf - --exclude=.git --exclude=.venv --exclude=data --exclude=__pycache__ . \
    | ssh "$PI" "mkdir -p ~/$DEST && tar xzf - -C ~/$DEST"
ssh -t "$PI" "cd ~/$DEST && ./setup.sh && sudo systemctl restart pluto-sa.service 2>/dev/null || true"
