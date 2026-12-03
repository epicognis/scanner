#!/usr/bin/env bash
# One-time Raspberry Pi setup. Run on the Pi from the project directory:
#   ./setup.sh
# Installs system packages, the Python venv, and a udev rule + systemd unit
# that start the analyzer automatically whenever the ADALM-PLUTO is plugged in.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DIR="$(pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"

echo "== apt packages"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip python3-numpy python3-scipy \
    libiio0 libiio-utils python3-libiio

echo "== python venv"
rm -rf .venv
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -q --upgrade pip
# pyadi-iio depends on 'pylibiio'; Debian's python3-libiio already provides
# the iio module, so install pyadi-iio without pulling a source build.
grep -v pyadi requirements.txt | .venv/bin/pip install -q -r /dev/stdin
.venv/bin/pip install -q --no-deps pyadi-iio
.venv/bin/python -c "import iio, adi, numpy, scipy, fastapi; print('python deps OK, libiio', iio.version)"

echo "== udev rule + systemd service"
chmod +x run.sh
sudo install -m 644 deploy/99-pluto-sa.rules /etc/udev/rules.d/99-pluto-sa.rules
sed -e "s|@USER@|$RUN_USER|g" -e "s|@DIR@|$DIR|g" deploy/pluto-sa.service \
    | sudo tee /etc/systemd/system/pluto-sa.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable pluto-sa.service
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=usb --action=add

sleep 2
if [[ -e /dev/pluto ]]; then
    echo "Pluto detected; service: $(systemctl is-active pluto-sa.service)"
else
    echo "Pluto not attached; the service will start when it is plugged in."
fi
echo "UI: http://$(hostname -I | awk '{print $1}'):8800/"
