#!/bin/bash
# MicroBot Sense: install as a service on a Raspberry Pi (Raspberry Pi OS).
# Run it in the folder that contains sense_app.py:   bash install.sh
# It installs BlueZ and bleak in a venv, asks for a web password and sets up a systemd service.
# (Messages are German, like the app.)
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="$(id -un)"

if [ ! -f "$DIR/sense_app.py" ] || [ ! -f "$DIR/sense_app.html" ]; then
  echo "sense_app.py und sense_app.html müssen im selben Ordner wie install.sh liegen."
  exit 1
fi

echo "== Pakete installieren (Bluetooth, Python) =="
sudo apt-get update
sudo apt-get install -y python3-venv bluetooth bluez
# Raspberry Pi OS often ships with Bluetooth soft-blocked by rfkill: unblock it
sudo rfkill unblock bluetooth || true
sudo systemctl restart bluetooth || true

echo "== Python-Umgebung mit bleak einrichten =="
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install --upgrade pip
"$DIR/venv/bin/pip" install bleak

echo
echo "== Passwort für die Weboberfläche festlegen =="
while true; do
  read -r -s -p "Passwort: " PW1; echo
  read -r -s -p "Wiederholen: " PW2; echo
  if [ -n "$PW1" ] && [ "$PW1" = "$PW2" ]; then break; fi
  echo "Leer oder nicht gleich – bitte nochmal."
done

# keep the password in its own file, readable by root only (systemd passes it as SENSE_PASSWORD)
printf 'SENSE_PASSWORD=%s\n' "$PW1" | sudo tee /etc/sense.env >/dev/null
sudo chmod 600 /etc/sense.env

echo "== Autostart einrichten (systemd) =="
sudo tee /etc/systemd/system/sense.service >/dev/null <<EOF
[Unit]
Description=MicroBot Sense Gateway
After=network-online.target bluetooth.target
Wants=network-online.target bluetooth.target

[Service]
User=$USER_NAME
WorkingDirectory=$DIR
EnvironmentFile=/etc/sense.env
ExecStart=$DIR/venv/bin/python -u $DIR/sense_app.py --headless --host 0.0.0.0
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now sense.service

echo
echo "Fertig. Die App läuft jetzt und startet nach jedem Neustart automatisch."
echo "Status:       sudo systemctl status sense"
echo "Live-Log:     journalctl -u sense -f"
echo "Oberfläche:   http://$(hostname -I | awk '{print $1}'):8765   (Benutzername egal, dein Passwort)"
