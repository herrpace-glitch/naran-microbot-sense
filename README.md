# MicroBot Sense – a replacement app

The Naran MicroBot Sense is a small battery-powered
room sensor (temperature, humidity, light, noise, air pressure, CO2/TVOC, movement). Naran discontinued
it and the official app no longer works well. This project brings the device back to life with a
single Python script that talks to it over Bluetooth LE and serves a dashboard in the browser.

It was built for one use case: a Sense in a weekend house, watched from home through a Raspberry Pi.
The dashboard answers one question first: **is everything fine, or is it freezing or getting damp and do
I need to drive there?** Everything else the sensor measures is shown below that.

<p>
  <img src="docs/screenshot-desktop.png" alt="Dashboard with an 'all good' verdict, big temperature and humidity numbers and a grid of other readings" width="640">
  <img src="docs/screenshot-mobile-dark.png" alt="The same dashboard on a phone in dark mode" width="200">
</p>

> The user interface is in **German**. Code, comments and documentation are in English.

## Features

- Finds every Sense nearby (advertised name `mibs…`), logs in and reconnects on its own.
- Pairs new or factory-reset devices (the Sense flashes colours, you press its button on the right one).
- Live values plus 24 h / 7 day charts for temperature and humidity, with your limits shaded.
- A plain-language verdict ("Alles in Ordnung", "Es wird zu kalt", "Keine aktuellen Daten", ...).
- Every measurement is appended to a CSV file per device, downloadable from the dashboard.
- Power modes like the original app, or your own measuring interval.
- Switch the noise and CO2/VOC sensors, set movement sensitivity, play the buzzer.
- Push notifications through [ntfy](https://ntfy.sh): frost, high humidity, no data, battery at 20 % or dropping unusually fast (asked every 6 h).
- Optional heartbeat to [healthchecks.io](https://healthchecks.io), so you hear about it when the Pi itself goes offline.
- A simple burglar alarm ("Alarmanlage"): it learns the normal noise level and how often the sensor
  moves, and alerts on clear deviations. It can also sound the buzzer on the Sense.
- Runs on macOS, Linux and Windows (anything [bleak](https://github.com/hbldh/bleak) supports), or headless on a Raspberry Pi.
- No password needed from your own devices on [Tailscale](https://tailscale.com); a password for everything else.
- A demo mode with two simulated devices, so you can try the UI without hardware.

Not supported: reading the on-device history (firmware 1.3.8 always returns it empty) and switching
off the light or pressure sensor (the firmware has no command for that).

## Quick start

Requires Python 3.9 or newer.

```sh
pip install bleak
python sense_app.py            # scans for devices and opens the dashboard
python sense_app.py --demo     # try it without a Sense
```

The dashboard is at <http://localhost:8765>. A Sense that was paired with the original app must be
factory-reset first (plug in USB, unplug it, press the button until the LED turns blue), then press
"Koppeln" in the dashboard settings.

Command line options:

| Option | Meaning |
|---|---|
| `addresses` | Fixed BLE addresses (Linux/Windows) or CoreBluetooth UUIDs (macOS) instead of scanning |
| `--port 8765` | Port of the web server |
| `--host 0.0.0.0` | Listen on the network, not only on localhost (set a password then) |
| `--password …` | Password for the web UI; also read from the environment variable `SENSE_PASSWORD` |
| `--always-password` | Ask Tailscale peers for the password too |
| `--headless` | Gateway mode: no browser window, logs to stdout |
| `--no-scan` | Only use known or given devices |
| `--no-alerts` | Do not send push notifications |
| `--demo` | Two simulated devices, no Bluetooth needed |

## Raspberry Pi gateway

A Raspberry Pi 3 A+ or anything newer with Bluetooth works. On Raspberry Pi OS:

```sh
mkdir -p ~/sense && cd ~/sense
# copy sense_app.py, sense_app.html and install.sh into this folder, then:
bash install.sh
```

`install.sh` installs BlueZ, creates a virtual environment with bleak, unblocks Bluetooth (it is often
soft-blocked by rfkill), asks for a web password (stored in `/etc/sense.env`, readable by root only) and
sets up a systemd service that starts on boot:

```sh
sudo systemctl status sense      # is it running?
journalctl -u sense -f           # live log
```

To reach the dashboard from anywhere, install Tailscale on the Pi and on your phone or laptop and open
`http://<pi-name>:8765`. Use `http://`, not `https://`. A step-by-step guide in German, including ntfy and
healthchecks.io, is in [docs/ANLEITUNG.de.md](docs/ANLEITUNG.de.md).

## Files the app writes

All next to `sense_app.py`. They contain your own data and are listed in `.gitignore`.

| File | Content |
|---|---|
| `sense_geraete.json` | Known devices, names, settings and recent movements |
| `sense_config.json` | Notification settings, including your ntfy topic and token |
| `sense_messwerte_<name>.csv` | Every measurement (semicolon separated, decimal comma) |

## How it works

`sense_app.py` is a single asyncio program with no dependency besides bleak:

- **Hub** owns the one scanner and a global Bluetooth lock. BlueZ only allows one radio operation at a time,
  so scanning and connecting never overlap. It also releases links that BlueZ keeps after a crash;
  otherwise the Sense stops advertising and looks gone.
- **Sense** is one device: its connection loop with back-off, packet assembly, commands, pairing and state.
- **Alerter** checks all devices once a minute and sends push messages when a rule starts or ends
  (with hysteresis), and runs the burglar alarm.
- A tiny HTTP server serves `sense_app.html` and a JSON API (`GET /api/state`, `POST /api/...`).

`sense_app.html` is a single page without build step or external files. It polls `/api/state` every
three seconds.

The Bluetooth protocol is documented in [PROTOCOL.md](PROTOCOL.md). If you have a Sense with other firmware,
or find out what a still unknown byte means, please open an issue.

## A warning about endpoint 0x0002

Writing an empty or one-byte body to endpoint `0x0002` sets the movement threshold to 0. The Sense then
reports "moving" forever, and only a two-byte value (for example `33 00`, the factory default) or an empty
battery brings it back. The app refuses such writes, also in the manual command console.

## Disclaimer

This is an independent project. It is not affiliated with, endorsed by or supported by Naran. The protocol
was worked out for interoperability from Bluetooth captures and from studying how the original Android app
talks to the device. No code from the original app is included. Use at your own risk; a burglar alarm built
from a hobby sensor is no replacement for a real one.

## License

[MIT](LICENSE) © 2026 Subliminal Society
