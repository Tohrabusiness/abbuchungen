#!/usr/bin/env bash
# Installiert den Server-Monitor nach /opt/server-monitor und startet ihn als Dienst.
# Aufruf im Ordner server-monitor:  sudo ./install.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Bitte mit sudo ausführen: sudo ./install.sh"; exit 1; }
cd "$(dirname "$0")"

if ! python3 -c "import psutil" 2>/dev/null; then
  echo "Installiere psutil …"
  if command -v apt-get >/dev/null; then apt-get install -y python3-psutil
  elif command -v dnf >/dev/null; then dnf install -y python3-psutil
  elif command -v pacman >/dev/null; then pacman -S --noconfirm python-psutil
  else pip3 install psutil; fi
fi

mkdir -p /opt/server-monitor
cp -r monitor.py web /opt/server-monitor/
[ -f /opt/server-monitor/config.json ] || cp config.example.json /opt/server-monitor/config.json
cp server-monitor.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now server-monitor
systemctl restart server-monitor

port=$(python3 -c "import json;print(json.load(open('/opt/server-monitor/config.json')).get('port',8085))")
ip=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
echo "Fertig. Öffne im Browser:  http://${ip:-<server-ip>}:${port}"
echo "Einstellungen: /opt/server-monitor/config.json  (danach: sudo systemctl restart server-monitor)"
