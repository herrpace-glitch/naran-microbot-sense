#!/usr/bin/env python3
"""
MicroBot Sense – a replacement app for the discontinued Naran MicroBot Sense.

One Python file (asyncio + bleak) talks to one or more Sense devices over Bluetooth LE and serves a
small web dashboard (sense_app.html) with live values, history charts, push alerts via ntfy and a
simple burglar alarm. It runs on a Mac/PC or headless on a Raspberry Pi.

Usage:
    pip install bleak
    python sense_app.py                          # find all MicroBot Sense ("mibs") automatically
    python sense_app.py <address> [<address>]    # or fixed addresses / CoreBluetooth UUIDs
    python sense_app.py --demo                   # no hardware: two simulated devices
    python sense_app.py --help                   # all options (port, password, headless, ...)

Then open http://localhost:8765 in a browser.

What it does:
  * connects to every Sense it finds and logs in (0xFA00, empty secret)
  * pairs new or factory-reset devices ("Koppeln" in the UI, then press the button on the device)
  * reconnects automatically, remembers devices and names (sense_geraete.json)
  * shows values live and appends every measurement to one CSV per device (sense_messwerte_<name>.csv)
  * power modes like the original app ("Extrem sparsam" ... "Echtzeit") or a custom interval
  * push messages (ntfy) for frost, humidity, silence, low battery and the burglar alarm
  * a manual command console for experiments (0xFA02, probably "remove pairing", is blocked)

The UI text is German (it was built for a weekend house in Germany); code and comments are English.
See PROTOCOL.md for the full Bluetooth protocol. In short:
  Service 0x1831 / characteristic 0x2A89, 20-byte packets.
  Header: id(2) type(1: 00 request/response, 10 event) count(2 LE) otp(3)
          endpoint(2 LE) 8 bytes extra, magic(2: de cd from the app / 34 12 from the device)
  Data:   id(2) 1f/0f seq(1, ff = last) 16 bytes payload
"""

import argparse
import asyncio
import base64
import csv
import datetime as dt
import json
import os
import random
import re
import shutil
import signal
import struct
import sys
import time
import urllib.request
from collections import deque

APP_VERSION = "0.15"
CHAR_UUID = "00002a89-0000-1000-8000-00805f9b34fb"
PORT_DEFAULT = 8765
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEVICES_FILE = os.path.join(BASE_DIR, "sense_geraete.json")
CONFIG_FILE = os.path.join(BASE_DIR, "sense_config.json")
BLOCKED_ENDPOINTS = {0xFA02}          # probably "remove": would undo the pairing

EP_CONNECT = 0xFA00
EP_PAIR = 0xFA01
EP_BATTERY = 0xFA04
EP_REVEAL = 0xFA05
EP_PAIRING_COLOR = 0xFA08
EP_STATUS = 0xFA0A
EP_BUTTON = 0xFA0C
EP_MEASURE_EVENT = 0x0000
EP_TIMER = 0x0001                     # measurement interval: 2 x uint16 LE seconds (moving, still), confirmed
EP_TIMED_MEASURE = 0x0002             # event: timed measurement (same payload as 0x0000)
EP_CHEM = 0x0003                      # CO2/VOC sensor: state, mode (1 byte each)
EP_NOISE = 0x0004
EP_ALARM = 0x0006                      # play_piezo: duration (s), melody 1-3, 1 byte each (confirmed)
EP_INFO = 0x0005                       # get_info (probably; harmless when sent empty, answers empty)
EP_HISTORY = 0x0007                    # get_history (probably); firmware 1.3.8 always answers empty
EP_USB = 0x0008                        # get_usb_state (probably)
EP_GET_MEASURE = 0x0000                # request: measure now (confirmed: measurement arrives ~2 s later)
EP_SENSITIVITY = 0x0002                # movement threshold, uint16 LE 3..255, higher = less sensitive
                                       # WARNING: an empty or 1-byte body sets it to 0 -> the Sense reports "moving" forever
EP_MOVEMENT_EVENT = 0x0001             # event: 01 = being moved, 00 = still (confirmed)
# Levels as in the original app: slider 0..100 % in steps of 20, value = 255 - 2.55 * percent (min. 3)
SENSITIVITY_LEVELS = [(0, "sehr unempfindlich"), (20, "unempfindlich"), (40, "eher unempfindlich"),
                      (60, "mittel"), (80, "empfindlich (Werkseinstellung)"), (100, "sehr empfindlich")]
PAIR_BODY = b"d"                       # pairing request body that worked on the first device

# Power modes as in the original app (device.js _changedPerformanceMode)
#   chem: state 0 off / 1 on / 2 forced, mode 0 low power / 1 normal / 2 fast
MODES = {
    "extrem_sparsam": {"label": "Extrem sparsam", "chem": (0, 1), "laerm": False, "timer": 600},
    "sparsam":        {"label": "Sparsam",        "chem": (0, 0), "laerm": True,  "timer": 300},
    "normal":         {"label": "Normal",         "chem": (2, 1), "laerm": True,  "timer": 60},
    "hoch":           {"label": "Hohe Leistung",  "chem": (2, 2), "laerm": True,  "timer": 30},
    "echtzeit":       {"label": "Echtzeit",       "chem": (2, 2), "laerm": True,  "timer": 5},
}

ERROR_TEXT = {
    0x04: "Inhalt zu lang",
    0x08: "unbekannter Befehl",
    0x0A: "Sense ist schon gekoppelt (vorher zurücksetzen)",
    0x0D: "Inhalt fehlt/falsch",
    0x13: "nicht angemeldet",
}
# Pairing LED colours as named by the original app (MIBService.colorName): 3 yellow, 5 magenta, 6 cyan
COLOR_NAMES = {3: "gelb", 5: "magenta", 6: "cyan"}


# --------------------------------------------------------------------------- protocol

def build_request(endpoint: int, body: bytes = b""):
    rid = random.randint(0x0100, 0xFFFF).to_bytes(2, "big")
    if rid == b"\x10\xa7":
        rid = b"\x10\xa8"
    chunks = [body[i:i + 16] for i in range(0, len(body), 16)] or [b""]
    head = bytearray(20)
    head[0:2] = rid
    struct.pack_into("<H", head, 3, len(chunks))
    struct.pack_into("<H", head, 8, endpoint)
    head[18:20] = b"\xde\xcd"
    packets = [bytes(head)]
    for i, c in enumerate(chunks):
        seq = 0xFF if i == len(chunks) - 1 else i + 1
        packets.append(rid + bytes([0x1F, seq]) + c.ljust(16, b"\x00"))
    return rid, packets


class Message:
    def __init__(self, head: bytes, data: bytes):
        self.rid = head[0:2]
        self.kind = head[2]                      # 0x00 response, 0x10 event
        self.count = struct.unpack_from("<H", head, 3)[0]
        self.endpoint = struct.unpack_from("<H", head, 8)[0]
        self.extra = head[10:18]
        self.data = data

    @property
    def is_event(self):
        return self.kind == 0x10

    def label(self):
        k = "Ereignis" if self.is_event else "Antwort"
        return f"{k} 0x{self.endpoint:04X}"


class Assembler:
    """Reassembles header and data packets into messages, keyed by message id."""

    def __init__(self):
        self.pending = {}

    def feed(self, p: bytes):
        if len(p) != 20:
            return None
        rid = p[0:2]
        if p[2] & 0x0F == 0x0F:               # data packet
            entry = self.pending.get(rid)
            if entry is None:
                return None
            entry["data"].append(p)
        else:                                  # header packet
            self.pending[rid] = {"head": p, "data": []}
            entry = self.pending[rid]
        head = entry["head"]
        n = struct.unpack_from("<H", head, 3)[0]
        data = entry["data"]
        if len(data) >= n and (n == 0 or data[-1][3] == 0xFF):
            del self.pending[rid]
            return Message(head, b"".join(d[4:] for d in data))
        return None


def decode_measurement(d: bytes):
    """Decodes the 16-byte measurement of event 0x0000 (button / measure now) or 0x0002 (timer).
       Field names match the original app (temperature, humidity, illuminance, noise, pressure/25600,
       movement, co2, tvoc, chemical_state, is_calibrating):
         0      temperature °C, signed
         1      relative humidity %
         2      movement: 0 = still, 1 = moving
         3-4    illuminance lx, LE
         5      noise dB (uncalibrated, peak-like; only valid while the noise sensor is on)
         6-9    pressure, LE, divide by 25600 for hPa
         10, 11 probably CO2 mode and "calibrating"
         12-13  CO2 ppm, LE (0 = warming up, 400 = start value)
         14-15  TVOC ppb, LE
       Keys stay German because they are also the CSV column names."""
    if len(d) < 16:
        return None
    temp = d[0] - 256 if d[0] > 127 else d[0]
    return {
        "temperatur": temp,
        "luftfeuchte": d[1],
        "helligkeit": int.from_bytes(d[3:5], "little"),
        "laerm": d[5],
        "luftdruck": round(struct.unpack_from("<I", d, 6)[0] / 25600.0, 2),
        "bewegt": d[2],
        "co2": int.from_bytes(d[12:14], "little"),
        "tvoc": int.from_bytes(d[14:16], "little"),
        "feld_2": d[11],      # column name kept for old CSV files; now holds byte 11
        "feld_10": d[10],
        "roh": d[:16].hex(" "),
    }


def decode_connect(d: bytes):
    if len(d) < 15:
        return {"roh": d.hex(" ")}
    return {
        "status": d[0],
        "mac": ":".join(f"{b:02X}" for b in d[1:7]),
        "modell": d[7:9].hex(),
        "firmware": f"{d[11]}.{d[12]}.{d[13]}",
        "batterie": d[14],
        "roh": d.hex(" "),
    }


# --------------------------------------------------------------------------- storage

def load_known():
    try:
        with open(DEVICES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_known(known):
    tmp = DEVICES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(known, f, indent=2, ensure_ascii=False)
    os.replace(tmp, DEVICES_FILE)


CSV_COLUMNS = ["zeit", "geraet", "temperatur", "luftfeuchte", "helligkeit", "laerm", "luftdruck",
               "co2", "tvoc", "bewegt", "feld_2", "feld_10", "roh"]


def fmt_seconds(sec):
    sec = int(sec)
    if sec % 60 == 0 and sec >= 60:
        return f"{sec // 60} min"
    return f"{sec} s"


def default_name(address, mac=None):
    """Stable default name such as 'Sense 8F1F', independent of discovery order."""
    key = re.sub(r"[^0-9A-Fa-f]", "", mac or address)[-4:].upper()
    return f"Sense {key}"


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", s).strip("_") or "sense"


def read_csv_history(path, limit=2000):
    """Loads recent measurements from the CSV so charts and alerts survive a restart."""
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as f:
        r = csv.reader(f, delimiter=";")
        header = next(r, None)
        if header != CSV_COLUMNS:
            return []
        for line in r:
            try:
                row = dict(zip(CSV_COLUMNS, line))
                t = dt.datetime.strptime(row["zeit"], "%Y-%m-%d %H:%M:%S").timestamp()
                num = lambda k: float(row[k].replace(",", ".")) if row[k] not in ("", None) else None
                rows.append({"t": t, "zeit": row["zeit"], "temperatur": num("temperatur"),
                             "luftfeuchte": num("luftfeuchte"), "helligkeit": num("helligkeit"),
                             "laerm": num("laerm"), "luftdruck": num("luftdruck"), "co2": num("co2"),
                             "tvoc": num("tvoc"), "bewegt": num("bewegt"), "roh": row.get("roh", "")})
            except (ValueError, KeyError):
                continue
    return rows[-limit:]


def append_csv(path, row):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            header = f.readline().strip().split(";")
        if header != CSV_COLUMNS:       # old column layout -> move the file aside
            os.rename(path, path.replace(".csv", f"_alt_{dt.datetime.now():%Y%m%d_%H%M%S}.csv"))
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        if new:
            w.writerow(CSV_COLUMNS)
        w.writerow([str(row[c]).replace(".", ",") if c == "luftdruck" else row[c] for c in CSV_COLUMNS])


def csv_download(dev):
    """All stored measurements of one Sense as CSV (semicolon, decimal comma, BOM, so it opens directly
    in a German Excel/Numbers). In demo mode it is generated from the in-memory history."""
    import io
    if dev.demo is None and os.path.exists(dev.csv_path()):
        with open(dev.csv_path(), "rb") as f:
            return "\ufeff".encode() + f.read()
    if not dev.history:
        return None
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["zeit", "geraet", "temperatur", "luftfeuchte"])
    for p in dev.history:
        w.writerow([dt.datetime.fromtimestamp(p["t"]).strftime("%Y-%m-%d %H:%M:%S"), dev.name,
                    p.get("temperatur"), p.get("luftfeuchte")])
    return ("\ufeff" + buf.getvalue()).encode()


# --------------------------------------------------------------------------- device

class Sense:
    """One MicroBot Sense: its state and its Bluetooth connection loop."""

    def __init__(self, hub, address, name=None, demo=None):
        self.hub = hub
        self.address = address
        self.name = name or default_name(address)
        self.demo = demo                 # None, or a dict with demo settings
        self.client = None
        self.asm = Assembler()
        self.waiters = {}
        self.outbox = asyncio.Queue()
        self.last_movement = None
        self.moving = None
        saved = hub.known.get(address, {}).get("bewegungen", []) if hub and getattr(hub, "known", None) else []
        self.movements = deque(saved, maxlen=300)      # timestamps at which a movement started
        self.noise_over = 0                            # consecutive loud readings
        self.intrusion = None                          # last burglar alarm
        # state for the UI
        self.connection = "getrennt"
        self.authorized = False
        self.status = None
        self.device = {}
        self.battery = None
        # battery readings [(time, percent)], kept to spot an unusually fast drop
        self.battery_log = deque(hub.known.get(address, {}).get("batterie_verlauf", []) if hub and getattr(hub, "known", None) else [],
                                 maxlen=200)
        self.last = None
        self.last_time = None
        self.history = deque(maxlen=12000)     # enough for 7 days at a 1-minute interval
        self.log = deque(maxlen=300)
        self.counter = 0
        self.pairing = None              # None | "angefordert" | "warte auf Knopf" | "fertig" | error text
        self.pair_color = None
        self.pair_requested = False
        self.pair_done = asyncio.Event()
        self.settings = dict(hub.known.get(address, {}).get("settings", {})) if hub else {}
        self.new_measurement = asyncio.Event()
        self.syncing = False
        self.known_mac = (hub.known.get(address, {}).get("mac") if hub else None)
        self.last_ts = None              # time of the last measurement (for the "no data" alert)
        self.started = time.time()
        self.alerts = {}                 # rule -> {"aktiv", "seit", "gesendet", "text"}

    def set_battery(self, pct):
        """Stores a battery reading; one sample per hour (or on change) goes into battery_log."""
        self.battery = pct
        now = round(time.time())
        if not self.battery_log or self.battery_log[-1][1] != pct or now - self.battery_log[-1][0] > 3600:
            self.battery_log.append((now, pct))
            if self.hub:
                self.hub.remember(self)

    def battery_drop(self, hours=48):
        """Percentage points lost within the last `hours` (highest reading in the window minus the current one)."""
        if self.battery is None:
            return 0
        recent = [p for t, p in self.battery_log if time.time() - t < hours * 3600]
        return max(recent + [self.battery]) - self.battery

    # ----- UI state
    def add_log(self, text):
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.counter += 1
        self.log.append({"n": self.counter, "t": ts, "text": text})

    def to_json(self):
        return {
            "id": self.address,
            "name": self.name,
            "connection": self.connection,
            "authorized": self.authorized,
            "status": self.status,
            "device": self.device,
            "battery": self.battery,
            "last": self.last,
            "last_time": self.last_time,
            "history": self.history_for_ui(),
            "log": list(self.log),
            "pairing": self.pairing,
            "pair_color": self.pair_color,
            "settings": self.settings,
            "syncing": self.syncing,
            "last_ts": self.last_ts,
            "fest": bool(self.hub.known.get(self.address, {}).get("fest")) if self.hub else False,
            "aktiv": self.wanted() if self.hub else True,
            "alerts": {k: {"seit": v["seit"], "text": v["text"]} for k, v in self.alerts.items() if v["aktiv"]},
            "moving": self.moving,
            "last_movement": self.last_movement,
            "waechter": self.hub.alerter.waechter_state(self) if self.hub and self.hub.alerter else None,
        }

    def load_history(self):
        rows = read_csv_history(self.csv_path(), limit=12000)
        for r in rows:
            self.history.append({k: r[k] for k in ("t", "temperatur", "luftfeuchte", "helligkeit", "laerm",
                                                   "luftdruck", "co2", "tvoc", "bewegt")})
        if rows:
            last = rows[-1]
            self.last = {k: (int(v) if isinstance(v, float) and k != "luftdruck" else v) for k, v in last.items()}
            self.last_time = last["zeit"]
            self.last_ts = last["t"]
            self.add_log(f"{len(rows)} gespeicherte Messungen geladen (letzte: {last['zeit']})")

    def history_for_ui(self, days=7, max_points=900):
        """History of the last days, evenly thinned out (the newest point is always kept)."""
        cutoff = time.time() - days * 86400
        hist = [h for h in self.history if h["t"] >= cutoff]
        if len(hist) <= max_points:
            return hist
        step = len(hist) / max_points
        thin = [hist[int(i * step)] for i in range(max_points)]
        if thin[-1] is not hist[-1]:
            thin.append(hist[-1])
        return thin

    def csv_path(self):
        key = (self.device.get("mac") or self.known_mac or self.address).replace(":", "")
        return os.path.join(BASE_DIR, f"sense_messwerte_{safe_name(key)}.csv")

    # ----- incoming packets
    def on_packet(self, p: bytes):
        msg = self.asm.feed(p)
        if msg is None:
            return
        fut = self.waiters.pop(msg.rid, None)
        if fut and not fut.done():
            fut.set_result(msg)
        self.handle(msg)

    def handle(self, m: Message):
        if m.endpoint == EP_STATUS and m.is_event:
            code = m.data[1] if len(m.data) > 1 else -1
            self.add_log(f"Status/Fehler e0 {code:02x} ({ERROR_TEXT.get(code, '?')})")
            return
        if m.endpoint in (EP_MEASURE_EVENT, EP_TIMED_MEASURE) and m.is_event:
            v = decode_measurement(m.data)
            if v:
                now = dt.datetime.now()
                v["zeit"] = now.strftime("%Y-%m-%d %H:%M:%S")
                self.last = v
                self.last_time = v["zeit"]
                self.last_ts = now.timestamp()
                self.new_measurement.set()
                armed = bool(self.hub and self.hub.alerter and self.hub.alerter.armed())
                self.history.append({"t": now.timestamp(), "scharf": armed, **{k: v[k] for k in
                                     ("temperatur", "luftfeuchte", "helligkeit", "laerm", "luftdruck",
                                      "co2", "tvoc", "bewegt")}})
                if self.hub and self.hub.alerter:
                    asyncio.get_event_loop().create_task(self.hub.alerter.on_measurement(self))
                if self.demo is None:
                    try:
                        append_csv(self.csv_path(), {**v, "geraet": self.name})
                    except OSError as e:
                        self.add_log(f"CSV-Fehler: {e}")
                self.add_log(f"Messung: {v['temperatur']} °C, {v['luftfeuchte']} %, {v['helligkeit']} lx, "
                             f"Lärm {v['laerm']}, CO2 {v['co2']}, TVOC {v['tvoc']}, "
                             f"{'bewegt' if v['bewegt'] else 'ruhig'}, {v['luftdruck']} hPa  [{v['roh']}]")
            return
        if m.endpoint == EP_MOVEMENT_EVENT and m.is_event and m.data:
            moving = m.data[0] == 1
            self.moving = moving
            if moving:
                self.last_movement = time.time()
                self.movements.append(round(self.last_movement))
                if self.hub:
                    self.hub.remember(self)
                    if self.hub.alerter:
                        asyncio.get_event_loop().create_task(self.hub.alerter.on_movement(self))
            self.add_log("Bewegung: wird bewegt" if moving else "Bewegung: liegt wieder still")
            return
        if m.endpoint == EP_BATTERY:
            if m.data:
                self.set_battery(m.data[0])
            extra = f", Rohwert {int.from_bytes(m.data[4:6], 'little')}" if len(m.data) >= 6 else ""
            self.add_log(f"Batterie: {self.battery} %{extra}")
            return
        if m.endpoint == EP_BUTTON and m.is_event:
            if m.data[:1] == b"\x06":
                self.add_log("Knopf gedrückt")
            return
        if m.endpoint == EP_PAIRING_COLOR and m.is_event:
            c = m.data[0] if m.data else 0
            self.pair_color = COLOR_NAMES.get(c, str(c))
            self.pairing = "warte auf Knopf"
            self.add_log(f"Koppeln: Zielfarbe {self.pair_color} – Knopf drücken, sobald der Sense {self.pair_color} blinkt")
            return
        if m.endpoint == EP_PAIR and m.is_event:
            self.add_log(f"Koppeln: Sense meldet Abschluss [{m.extra.hex(' ')} | {m.data.hex(' ')}]")
            self.pair_done.set()
            return
        if not m.is_event:
            return  # responses to our own requests are logged by the sender
        self.add_log(f"{m.label()} zusatz={m.extra.hex(' ')} daten={m.data.hex(' ') or '-'}")

    # ----- sending
    async def request(self, endpoint, body=b"", timeout=3.0):
        rid, packets = build_request(endpoint, body)
        fut = asyncio.get_running_loop().create_future()
        self.waiters[rid] = fut
        for p in packets:
            await self.write(p)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.waiters.pop(rid, None)
            return None

    async def write(self, p: bytes):
        if self.demo is not None:
            await self.demo_device(p)
        else:
            await self.client.write_gatt_char(CHAR_UUID, p, response=True)

    async def authorize(self):
        m = await self.request(EP_CONNECT, b"")
        if m is None:
            self.add_log("Anmeldung: keine Antwort")
            return False
        if m.endpoint == EP_STATUS:
            self.add_log("Anmeldung abgelehnt")
            return False
        info = decode_connect(m.data)
        if info.get("mac") and self.name == default_name(self.address):
            self.name = default_name(self.address, info["mac"])
        self.device = info
        self.status = info.get("status")
        if "batterie" in info:
            self.set_battery(info["batterie"])
        ok = self.status == 1
        self.authorized = ok
        self.add_log(f"Anmeldung: Status {self.status} "
                     f"({'angemeldet' if ok else 'nicht mit dieser App gekoppelt'}), "
                     f"Firmware {info.get('firmware')}, Batterie {info.get('batterie')} %")
        if info.get("mac"):
            self.hub.remember(self)
        return ok

    async def pair(self):
        """Pairing: request -> the Sense flashes colours -> user presses the button on the right one -> done -> log in."""
        self.pair_done.clear()
        self.pair_color = None
        self.pairing = "angefordert"
        self.add_log("Koppeln: Anfrage gesendet, warte auf Farbe ...")
        m = await self.request(EP_PAIR, PAIR_BODY)
        if m is None or m.endpoint == EP_STATUS:
            code = m.data[1] if m is not None and len(m.data) > 1 else None
            self.pairing = "abgelehnt – " + (ERROR_TEXT.get(code, f"Code {code:02x}") if code is not None
                                             else "keine Antwort")
            self.add_log(f"Koppeln: {self.pairing}. Ist der Sense zurückgesetzt (LED blau)?")
            return False
        try:
            await asyncio.wait_for(self.pair_done.wait(), 30)
        except asyncio.TimeoutError:
            self.pairing = "kein Knopfdruck erkannt – nochmal versuchen"
            self.add_log("Koppeln: Zeit abgelaufen")
            return False
        ok = await self.authorize()
        self.pairing = "fertig" if ok else "Abschluss gemeldet, Anmeldung aber fehlgeschlagen"
        self.pair_color = None
        return ok

    # ----- connection loop
    async def run(self):
        if self.demo is not None:
            await self.run_demo()
            return
        from bleak import BleakClient
        fails = 0
        last_err, repeats = None, 0
        while True:
            if not self.wanted():
                self.connection = "nicht zugeordnet"
                await asyncio.sleep(5)
                continue
            self.connection = "suche"
            if fails == 0 or fails % 3 == 0:
                # Is BlueZ still holding an old link (e.g. after the app was killed)? Then the Sense
                # does not advertise and stays invisible, so release it first.
                if await self.hub.release_stale(self.address):
                    self.add_log("Alte Bluetooth-Verbindung gelöst")
            # wait until the scanner sees the Sense; otherwise try the address directly
            ble = await self.hub.wait_seen(self.address, timeout=90 if fails < 3 else 180)
            if not self.wanted():
                continue
            gone = asyncio.Event()
            worker = None
            try:
                self.connection = "verbinde"
                self.asm = Assembler()
                async with self.hub.bt_lock:          # BlueZ allows only one radio operation at a time
                    self.client = BleakClient(ble or self.address, timeout=20.0,
                                              disconnected_callback=lambda _c: gone.set())
                    await self.client.connect()
                fails, last_err, repeats = 0, None, 0
                await self.client.start_notify(CHAR_UUID, lambda _s, d: self.on_packet(bytes(d)))
                self.connection = "verbunden"
                self.add_log("Verbunden")
                ok = await self.authorize()
                if not ok and self.pair_requested:
                    # not paired: the Sense hangs up after ~10 s, so pair right away
                    self.pair_requested = False
                    await self.pair()
                worker = asyncio.create_task(self.process_outbox(gone))
                # The on-device history (0x0007) is not queried: firmware 1.3.8 returns nothing there, not even
                # after 16 h without a connection.
                battery_asked = time.time()        # the login answer already carried the battery level
                while not gone.is_set():
                    if time.time() - battery_asked > 6 * 3600:     # ask again every 6 h on a long connection
                        battery_asked = time.time()
                        try:
                            await self.send_command(EP_BATTERY)
                        except Exception as e:
                            self.add_log(f"Batterie-Abfrage fehlgeschlagen: {e}")
                    if not self.wanted():
                        self.add_log("Nicht mehr zugeordnet – trenne die Verbindung")
                        break
                    try:
                        await asyncio.wait_for(gone.wait(), 5)
                    except asyncio.TimeoutError:
                        pass
                else:
                    self.add_log("Verbindung getrennt")
            except Exception as e:
                fails += 1
                text = explain_ble_error(e)
                if text != last_err or repeats % 20 == 19:
                    self.add_log(text + (f" (Versuch {fails})" if fails > 1 else ""))
                    repeats = 0 if text != last_err else repeats + 1
                else:
                    repeats += 1
                last_err = text
            finally:
                if worker:
                    worker.cancel()
                self.connection = "getrennt"
                self.authorized = False
                try:
                    if self.client and self.client.is_connected:
                        await self.client.disconnect()
                except Exception:
                    pass
            # back off on repeated failures: 3, 6, 12, 24, 48, 60 s
            await asyncio.sleep(min(60, 3 * 2 ** (fails - 1)) if fails else 3)

    def wanted(self):
        return self.hub.is_wanted(self.address)

    async def process_outbox(self, gone):
        while not gone.is_set():
            ep, body, fut = await self.outbox.get()
            try:
                if ep == "pair":
                    ok = await self.pair()
                    fut.set_result("gekoppelt" if ok else (self.pairing or "fehlgeschlagen"))
                    continue
                m = await self.request(ep, body)
                if m is None:
                    res = "keine Antwort"
                elif m.endpoint == EP_STATUS:
                    code = m.data[1] if len(m.data) > 1 else -1
                    res = f"Fehler {code:02x} ({ERROR_TEXT.get(code, '?')})"
                else:
                    res = f"{m.label()} zusatz={m.extra.hex(' ')} daten={m.data.hex(' ') or '-'}"
                self.add_log(f"Befehl 0x{ep:04X} [{body.hex(' ') or 'leer'}] -> {res}")
                fut.set_result(res)
            except Exception as e:
                if not fut.done():
                    fut.set_result(f"Fehler: {e!r}")

    async def send_command(self, ep, body=b""):
        if ep == EP_SENSITIVITY and len(body) != 2:
            return ("abgelehnt: 0x0002 (Bewegungsschwelle) braucht genau 2 Byte, z. B. „33 00“ – "
                    "leer oder 1 Byte setzt die Schwelle auf 0")
        if ep in BLOCKED_ENDPOINTS:
            return "gesperrt (0xFA02 würde vermutlich die Kopplung lösen)"
        if self.connection != "verbunden":
            return "nicht verbunden"
        if isinstance(ep, int) and ep < 0xFA00 and not self.authorized:
            # when not paired the Sense acknowledges commands but ignores them
            return "nicht angemeldet – Sense erst koppeln"
        fut = asyncio.get_running_loop().create_future()
        await self.outbox.put((ep, body, fut))
        return await asyncio.wait_for(fut, 45)

    async def set_switch(self, key, endpoint, on):
        """Switches a sensor on/off and remembers it (the Sense cannot report the state back)."""
        if key == "chem":
            body = b"\x02\x01" if on else b"\x00\x01"   # as in the original app: FORCED/NORMAL or UNUSED
        else:
            body = b"\x01\x01" if on else b"\x00\x00"
        res = await self.send_command(endpoint, body)
        if res.startswith("Antwort"):
            self.settings[key] = {"an": bool(on), "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
            self.hub.remember(self)
            what = {"laerm": "Lärmsensor", "chem": "CO2/VOC-Sensor"}[key]
            msg = f"{what} {'eingeschaltet' if on else 'ausgeschaltet'} ✓"
            if on:
                msg += " – Wert erscheint bei der nächsten Messung (Knopf drücken)"
                if key == "chem":
                    msg += "; CO2 zeigt erst 0 (bereitet vor), dann 400 (Startwert), danach echte Werte"
            self.add_log(msg)
            return msg
        self.add_log(f"Schalten fehlgeschlagen: {res}")
        return f"nicht bestätigt: {res}"

    async def set_timer(self, seconds):
        seconds = max(5, min(int(seconds), 65535))
        res = await self.send_command(EP_TIMER, struct.pack("<HH", seconds, seconds))
        if res.startswith("Antwort"):
            self.settings["timer"] = {"sekunden": seconds, "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
            self.hub.remember(self)
            return f"Messintervall {fmt_seconds(seconds)} gesetzt ✓"
        return f"nicht bestätigt: {res}"

    async def set_sensitivity(self, percent):
        percent = max(0, min(100, int(percent)))
        value = max(3, round(255 - percent * 255 / 100))
        ep, fmt, body = EP_SENSITIVITY, "2 Byte", struct.pack("<H", value)
        res = await self.send_command(ep, body)
        label = dict(SENSITIVITY_LEVELS).get(percent, f"{percent} %")
        if res.startswith("Antwort"):
            self.settings["empfindlichkeit"] = {"prozent": percent, "wert": value, "format": fmt, "endpunkt": ep,
                                                "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
            self.hub.remember(self)
            msg = f"Bewegungsempfindlichkeit „{label}“ gesetzt (Schwelle {value}) ✓ – zum Prüfen den Sense sacht anstoßen"
            self.add_log(msg)
            return msg
        return f"nicht bestätigt: {res}"

    async def play_alarm(self, seconds=3, melody=1):
        seconds = max(1, min(10, int(seconds)))
        melody = max(1, min(3, int(melody)))     # the Sense only knows melodies 1-3; others stay silent
        r = await self.send_command(EP_ALARM, bytes([seconds, melody]))
        return f"Alarmton Melodie {melody}, {seconds} s: {r}"

    async def repair_movement(self):
        """Movement stuck on 'moving' (threshold 0)? Send the factory threshold 51 to 0x0002."""
        if self.connection != "verbunden" or not self.authorized:
            return "nicht verbunden oder nicht angemeldet"
        r = await self.set_sensitivity(80)
        return r if "✓" not in r else "Empfindlichkeit auf Werkseinstellung gesetzt ✓ – der Sense sollte gleich „liegt still“ melden"

    async def sync_now(self):
        """'Measure now': first the real command 0x0000 (get_measure). If nothing arrives, fall back to
        setting the timer to 5 s, waiting for a measurement and restoring the interval."""
        if not self.authorized:
            return "nicht angemeldet – Sense erst koppeln" if self.connection == "verbunden" else "nicht verbunden"
        if self.syncing:
            return "läuft schon …"
        self.syncing = True
        try:
            self.new_measurement.clear()
            r = await self.send_command(EP_GET_MEASURE)
            if r.startswith("Antwort"):
                try:
                    await asyncio.wait_for(self.new_measurement.wait(), 10)
                    self.add_log("Jetzt messen: Neue Messung erhalten ✓")
                    return "Neue Messung erhalten ✓"
                except asyncio.TimeoutError:
                    self.add_log("Jetzt messen: Sofort-Befehl ohne Messung – nehme den Umweg über den Timer")
        finally:
            self.syncing = False
        self.syncing = True
        prev = (self.settings.get("timer") or {}).get("sekunden")
        restore = prev or 60
        try:
            self.new_measurement.clear()
            r = await self.send_command(EP_TIMER, struct.pack("<HH", 5, 5))
            if not r.startswith("Antwort"):
                return f"nicht bestätigt: {r}"
            try:
                await asyncio.wait_for(self.new_measurement.wait(), 20)
                got = True
            except asyncio.TimeoutError:
                got = False
        finally:
            r2 = await self.send_command(EP_TIMER, struct.pack("<HH", restore, restore))
            self.syncing = False
        if not prev and r2.startswith("Antwort"):
            self.settings["timer"] = {"sekunden": restore, "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
            self.hub.remember(self)
        back = f"Intervall wieder {fmt_seconds(restore)}" + ("" if prev else " (vorher unbekannt)")
        if not r2.startswith("Antwort"):
            back = f"ACHTUNG: Intervall konnte nicht zurückgesetzt werden ({r2}) – bitte Stufe neu wählen"
        msg = ("Neue Messung erhalten ✓" if got else "Keine Messung innerhalb von 20 s") + " – " + back
        self.add_log(f"Jetzt messen: {msg}")
        return msg

    async def set_mode(self, key, custom_seconds=None):
        """Applies a power mode: CO2/VOC sensor, noise sensor and timer, like the original app."""
        if not self.authorized:
            return "nicht angemeldet – Sense erst koppeln" if self.connection == "verbunden" else "nicht verbunden"
        if key == "eigene":
            r = await self.set_timer(custom_seconds or 60)
            self.settings["modus"] = {"name": "eigene", "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
            self.hub.remember(self)
            self.add_log(f"Eigene Einstellung: {r}")
            return r
        mode = MODES[key]
        steps = []
        state, sens = mode["chem"]
        r1 = await self.send_command(EP_CHEM, bytes([state, sens]))
        steps.append(r1.startswith("Antwort"))
        if steps[-1]:
            self.settings["chem"] = {"an": state > 0, "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
        r2 = await self.send_command(EP_NOISE, b"\x01\x01" if mode["laerm"] else b"\x00\x00")
        steps.append(r2.startswith("Antwort"))
        if steps[-1]:
            self.settings["laerm"] = {"an": mode["laerm"], "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
        r3 = await self.set_timer(mode["timer"])
        steps.append("✓" in r3)
        ok = all(steps)
        if ok:
            self.settings["modus"] = {"name": key, "zeit": dt.datetime.now().strftime("%d.%m. %H:%M")}
        self.hub.remember(self)
        msg = (f"Stufe „{mode['label']}“ gesetzt ✓ – Messung alle {fmt_seconds(mode['timer'])}, "
               f"CO2/VOC {'an' if state else 'aus'}, Lärm {'an' if mode['laerm'] else 'aus'}") if ok \
            else f"Stufe „{mode['label']}“ nur teilweise gesetzt ({sum(steps)}/3 bestätigt)"
        self.add_log(msg)
        return msg

    async def start_pairing(self):
        if self.connection == "verbunden":
            return await self.send_command("pair")
        self.pair_requested = True
        self.pairing = "angefordert"
        self.add_log("Koppeln vorgemerkt – startet sofort beim nächsten Verbinden")
        return "vorgemerkt, startet beim Verbinden"

    # ----- demo mode (answers modelled on packets recorded from a real device)
    DEMO_MEASUREMENTS = [
        "16 2f 01 0f 00 54 6b 17 91 01 00 01 00 00 00 00",
        "15 2a 00 03 00 14 16 34 91 01 00 00 90 01 00 00",
        "17 2e 01 00 00 25 79 1f 91 01 00 00 c2 01 05 00",
        "15 2a 01 03 00 1d 6c 30 91 01 00 00 90 01 00 00",
    ]

    def demo_emit(self, rid: bytes, kind: int, ep: int, data: bytes, extra=b"\x00" * 8):
        chunks = [data[i:i + 16] for i in range(0, len(data), 16)]
        head = bytearray(20)
        head[0:2] = rid
        head[2] = kind
        struct.pack_into("<H", head, 3, len(chunks))
        head[5:8] = b"\xab\xcd\xef"
        struct.pack_into("<H", head, 8, ep)
        head[10:18] = extra
        head[18:20] = b"\x34\x12"
        self.on_packet(bytes(head))
        for i, c in enumerate(chunks):
            seq = 0xFF if i == len(chunks) - 1 else i + 1
            self.on_packet(rid + bytes([0x0F, seq]) + c.ljust(16, b"\x00"))

    async def demo_device(self, p: bytes):
        await asyncio.sleep(0.03)
        if p[2] != 0x00:
            return
        loop = asyncio.get_running_loop()
        rid = p[0:2]
        ep = struct.unpack_from("<H", p, 8)[0]
        rnd = lambda: random.randint(0x100, 0xFFFF).to_bytes(2, "big")
        if ep == EP_CONNECT:
            status = 1 if self.demo["paired"] else 3
            data = bytes([status]) + self.demo["mac"] + bytes.fromhex("0002000001030862") + \
                self.demo["mac"] + b"\xff" * 10 + b"\x00"
            loop.call_later(0.05, self.demo_emit, rid, 0x00, ep, data)
        elif ep == EP_PAIR:
            if self.demo["paired"]:
                loop.call_later(0.05, self.demo_emit, rid, 0x10, EP_STATUS, bytes([0xE0, 0x0A]) + bytes(14))
                return
            loop.call_later(0.05, self.demo_emit, rid, 0x00, ep, b"")
            loop.call_later(0.10, self.demo_emit, rnd(), 0x10, EP_PAIRING_COLOR, b"\x05",
                            bytes.fromhex("0100701700050000"))

            def finish():
                self.demo["paired"] = True
                self.demo_emit(rnd(), 0x10, EP_PAIR, b"", bytes.fromhex("0001002000000000"))
            loop.call_later(3.0, finish)
        elif ep == EP_BATTERY:
            loop.call_later(0.05, self.demo_emit, rid, 0x00, ep, b"\x60")
        elif ep <= 0x0008 or ep in (EP_REVEAL, 0xFA03, 0xFA06, 0xFA07, 0xFA09):
            loop.call_later(0.05, self.demo_emit, rid, 0x00, ep, b"")
        else:
            loop.call_later(0.05, self.demo_emit, rid, 0x10, EP_STATUS, bytes([0xE0, 0x08]) + bytes(14))

    def demo_backfill(self):
        """Made-up week of data for the demo charts (with a gap, as after a power cut)."""
        import math
        now = time.time()
        t = now - 7 * 86400
        drift = float(self.demo.get("history_drift", 0))
        while t < now - 300:
            if not (now - 4.2 * 86400 < t < now - 3.9 * 86400):   # a few hours without data
                day = math.sin((t % 86400) / 86400 * 2 * math.pi - 2.0)
                frac = (t - (now - 7 * 86400)) / (7 * 86400)
                self.history.append({"t": t,
                                     "temperatur": round(19.5 + 1.5 * day + drift * frac + random.uniform(-.4, .4)),
                                     "luftfeuchte": round(52 - 5 * day + random.uniform(-1, 1)),
                                     "helligkeit": None, "laerm": None, "luftdruck": None, "co2": None, "tvoc": None,
                                     "bewegt": None})
            t += 600
        self.last_ts = self.history[-1]["t"]

    async def run_demo(self):
        self.connection = "verbunden"
        self.add_log("Demo-Modus: simulierter Sense mit aufgezeichneten Daten")
        await self.authorize()
        if self.demo["paired"] and not self.history:
            self.demo_backfill()
        worker = asyncio.create_task(self.process_outbox(asyncio.Event()))
        i = random.randint(0, 3)
        try:
            while True:
                await asyncio.sleep(3 + random.random() * 2)
                if not self.authorized:
                    continue
                base = bytearray(bytes.fromhex(self.DEMO_MEASUREMENTS[i % 4]))
                base[0] += self.demo["offset"]
                self.demo_emit(random.randint(0x100, 0xFFFF).to_bytes(2, "big"), 0x10,
                               EP_TIMED_MEASURE, bytes(base), extra=bytes.fromhex("0bfa0020a4291ad9"))
                i += 1
        finally:
            worker.cancel()


# --------------------------------------------------------------------------- device management

def explain_ble_error(e):
    r = repr(e)
    if "InProgress" in r:
        return "Bluetooth ist gerade beschäftigt, versuche es gleich wieder"
    if "NotFound" in r or "was not found" in r:
        return "Sense nicht gefunden (außer Reichweite oder schläft) – suche weiter"
    if "TimeoutError" in r or "timed out" in r.lower():
        return "Sense antwortet nicht (Zeitüberschreitung) – versuche es wieder"
    return f"Verbindungsfehler: {r}"


class Hub:
    def __init__(self, demo=False):
        self.demo = demo
        self.devices = {}                 # address -> Sense
        self.known = {} if demo else load_known()
        self.tasks = []
        self.alerter = None
        self.bt_lock = asyncio.Lock()
        self.seen = {}                    # address -> (BLEDevice, time last seen)
        self.discover_new = True

    def fixed_mode(self):
        return any(v.get("fest") for v in self.known.values())

    def is_wanted(self, address):
        return not self.fixed_mode() or bool(self.known.get(address, {}).get("fest"))

    def set_fixed(self, address, on):
        self.known.setdefault(address, {})["fest"] = bool(on)
        if not self.demo:
            save_known(self.known)
        names = [self.devices[a].name for a, v in self.known.items() if v.get("fest") and a in self.devices]
        if not names:
            return "Keine feste Zuordnung mehr – alle gefundenen Sense werden verwendet"
        return "Fest zugeordnet: " + ", ".join(names) + ". Andere Sense werden ignoriert."

    async def release_stale(self, address):
        """Releases a link that BlueZ still holds although the app no longer uses it."""
        if self.demo or not sys.platform.startswith("linux") or not shutil.which("bluetoothctl"):
            return False
        if not re.fullmatch(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}", address):
            return False
        async def ctl(*args):
            p = await asyncio.create_subprocess_exec("bluetoothctl", *args, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.STDOUT)
            try:
                out, _ = await asyncio.wait_for(p.communicate(), 15)
            except asyncio.TimeoutError:
                p.kill()
                return ""
            return out.decode(errors="replace")
        async with self.bt_lock:
            info = await ctl("info", address)
            if "Connected: yes" not in info:
                return False
            await ctl("disconnect", address)
            await asyncio.sleep(2)
            return True

    async def shutdown(self):
        """Disconnects cleanly on exit so the devices start advertising again."""
        for d in self.devices.values():
            c = getattr(d, "client", None)
            try:
                if c is not None and c.is_connected:
                    await asyncio.wait_for(c.disconnect(), 5)
                    print(f"Getrennt: {d.name}")
            except Exception as e:
                print(f"Trennen von {d.name} fehlgeschlagen: {e!r}")

    async def wait_seen(self, address, timeout):
        end = time.time() + timeout
        while time.time() < end:
            e = self.seen.get(address)
            if e and time.time() - e[1] < 30:
                return e[0]
            await asyncio.sleep(1)
        return None

    def add(self, address, name=None, demo=None):
        if address in self.devices:
            return self.devices[address]
        name = name or self.known.get(address, {}).get("name")
        dev = Sense(self, address, name or default_name(address), demo)
        self.devices[address] = dev
        if not demo:
            dev.load_history()
        dev.task = asyncio.create_task(dev.run())
        self.tasks.append(dev.task)
        if not demo:
            self.remember(dev)
        return dev

    async def forget(self, address):
        """Removes a Sense from the list. If it shows up again it is only re-added when no device is pinned."""
        dev = self.devices.pop(address, None)
        if dev is None:
            return "unbekannt"
        t = getattr(dev, "task", None)
        if t:
            t.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(t, return_exceptions=True), 8)
            except asyncio.TimeoutError:
                pass
        c = getattr(dev, "client", None)
        try:
            if c is not None and c.is_connected:
                await asyncio.wait_for(c.disconnect(), 5)
        except Exception:
            pass
        self.known.pop(address, None)
        self.seen.pop(address, None)
        if not self.demo:
            save_known(self.known)
        return f"{dev.name} entfernt"

    def remember(self, dev):
        if self.demo:
            return
        entry = self.known.setdefault(dev.address, {})
        entry["name"] = dev.name
        if dev.settings:
            entry["settings"] = dev.settings
        if dev.device.get("mac"):
            entry["mac"] = dev.device["mac"]
        if dev.movements:
            entry["bewegungen"] = list(dev.movements)[-300:]
        if dev.battery_log:
            entry["batterie_verlauf"] = [list(x) for x in dev.battery_log]
        save_known(self.known)

    def rename(self, address, name):
        dev = self.devices[address]
        dev.name = (name or "").strip()[:40] or dev.name
        self.remember(dev)
        return dev.name

    async def discover_forever(self):
        """A single scan loop for everything: finds new devices and watches for known ones that dropped.
        It only scans while nobody else is using the radio (bt_lock)."""
        from bleak import BleakScanner
        while True:
            missing = [d for d in self.devices.values() if d.wanted() and d.connection != "verbunden"]
            look_new = self.discover_new and not self.fixed_mode()
            if not missing and not look_new:
                await asyncio.sleep(5)
                continue
            try:
                async with self.bt_lock:
                    found = await BleakScanner.discover(timeout=6.0, return_adv=True)
                now = time.time()
                for dev, adv in found.values():
                    name = adv.local_name or dev.name or ""
                    if dev.address in self.devices or name.lower().startswith("mibs"):
                        self.seen[dev.address] = (dev, now)
                    if look_new and name.lower().startswith("mibs") and dev.address not in self.devices:
                        d = self.add(dev.address)
                        d.add_log(f"Gefunden: {name} {dev.address}")
            except Exception as e:
                print(f"Suche fehlgeschlagen: {e!r}")
            await asyncio.sleep(4 if missing else 30)

    def to_json(self):
        return {"version": APP_VERSION,
                "alerts": self.alerter.to_json() if self.alerter else None,
                "now": time.time(),
                "sensitivity_levels": [{"percent": p, "label": l} for p, l in SENSITIVITY_LEVELS],
                "modes": [{"key": k, **{x: v[x] for x in ("label", "timer", "laerm")}, "chem": v["chem"][0] > 0}
                          for k, v in MODES.items()],
                "devices": [d.to_json() for d in self.devices.values()]}


# --------------------------------------------------------------------------- alerts (ntfy)

DEFAULT_CONFIG = {
    "ort": "Wochenendhaus",
    "ntfy": {"server": "https://ntfy.sh", "thema": "", "token": ""},
    # Heartbeat URL (e.g. healthchecks.io): pinged every 5 min while measurements arrive. If the pings
    # stop (power, Wi-Fi or Pi down), that service alerts you, which the Pi itself cannot do.
    "lebenszeichen_url": "",
    "alarme": {
        "aktiv": True,
        "temperatur_min": 8,         # °C, below: heating failed?
        "temperatur_max": None,      # °C, optional
        "luftfeuchte_max": 75,       # %, above: damp or water coming in?
        "funkstille_minuten": 120,   # no measurement for this long -> alert
        "batterie_min": 20,          # %, alert at or below
        "batterie_abfall": 10,       # percentage points lost within 48 h -> alert
        "erinnerung_stunden": 12,    # repeat while an alert is active (0 = never)
    },
    # burglar alarm ("Wächter"): learns what is normal and reports clear deviations
    "waechter": {"scharf": False, "laerm": True, "bewegung": True, "ton": False},
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            user = json.load(f)
        cfg["ort"] = user.get("ort", cfg["ort"])
        cfg["lebenszeichen_url"] = user.get("lebenszeichen_url", "")
        cfg["ntfy"].update(user.get("ntfy", {}))
        cfg["alarme"].update(user.get("alarme", {}))
        cfg["waechter"].update(user.get("waechter", {}))
    except FileNotFoundError:
        pass
    except json.JSONDecodeError as e:
        print(f"WARNUNG: {CONFIG_FILE} ist fehlerhaft ({e}) – nutze Standardwerte")
    return cfg


def save_config(cfg):
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_FILE)


def ntfy_send(cfg, title, message, priority=3, tags=()):
    """Sends a push message via ntfy (JSON publishing, so umlauts in the title work)."""
    n = cfg["ntfy"]
    if not n.get("thema"):
        return "kein ntfy-Thema eingestellt"
    body = json.dumps({"topic": n["thema"], "title": title, "message": message,
                       "priority": int(priority), "tags": list(tags)}).encode()
    req = urllib.request.Request(n.get("server", "https://ntfy.sh").rstrip("/"), data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    if n.get("token"):
        req.add_header("Authorization", "Bearer " + n["token"])
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return f"gesendet (HTTP {r.status})"
    except Exception as e:
        return f"Senden fehlgeschlagen: {e}"


class Alerter:
    """Checks all devices every minute and sends a push message when an alert starts or ends."""

    def __init__(self, hub, enabled=True):
        self.hub = hub
        self.enabled = enabled
        self.cfg = load_config()
        self.log = deque(maxlen=100)
        self.last_heartbeat = None

    def note(self, text):
        self.log.append({"t": dt.datetime.now().strftime("%d.%m. %H:%M"), "text": text})
        print(f"[Alarm] {text}")

    async def push(self, title, message, priority=3, tags=()):
        res = await asyncio.to_thread(ntfy_send, self.cfg, title, message, priority, tags)
        self.note(f"{title}: {message} -> {res}")
        return res

    # ----- burglar alarm
    LEARN_MIN = 100            # noise readings needed before noise alarms are active
    COOLDOWN = 30 * 60         # at most one message per kind and device per 30 min

    def armed(self):
        return bool(self.cfg["waechter"].get("scharf"))

    def noise_baseline(self, dev, now=None):
        """Normal noise level of the last 7 days, preferably from times when the alarm was armed (house empty).
        Limit = min(125, max(p99 + 5, median + 25)), i.e. clearly above the usual peaks."""
        now = now or time.time()
        pts = [p for p in dev.history if now - p["t"] < 7 * 86400 and isinstance(p.get("laerm"), (int, float))
               and p["laerm"] > 0]
        quiet = [p["laerm"] for p in pts if p.get("scharf")]
        vals, source = (quiet, "leeres Haus") if len(quiet) >= self.LEARN_MIN else ([p["laerm"] for p in pts], "alle Messungen")
        if len(vals) < self.LEARN_MIN:
            return {"lernt": True, "n": len(vals), "noetig": self.LEARN_MIN}
        vals = sorted(vals)
        med = vals[len(vals) // 2]
        p99 = vals[int(0.99 * (len(vals) - 1))]
        return {"lernt": False, "n": len(vals), "normal": med, "spitzen": p99,
                "grenze": min(125, max(p99 + 5, med + 25)), "quelle": source}

    def movement_rate(self, dev, now=None):
        """How many movements per day are normal (ignoring the last 10 minutes)?"""
        now = now or time.time()
        ev = [t for t in dev.movements if 600 < now - t < 7 * 86400]
        span_days = max(1.0, min(7.0, (now - min(dev.movements)) / 86400)) if dev.movements else 1.0
        return len(ev) / span_days

    def waechter_state(self, dev):
        b = self.noise_baseline(dev)
        return {"scharf": self.armed(), "laerm": b, "bewegungen_pro_tag": round(self.movement_rate(dev), 1),
                "alarm": dev.intrusion}

    async def intrusion_alarm(self, dev, kind, text):
        now = time.time()
        last = (dev.intrusion or {}).get("ts_" + kind, 0)
        dev.intrusion = {**(dev.intrusion or {}), "zeit": dt.datetime.now().strftime("%d.%m. %H:%M"),
                         "text": text, "art": kind, "ts_" + kind: last}
        dev.add_log(f"ALARMANLAGE: {text}")
        if now - last < self.COOLDOWN:
            return
        dev.intrusion["ts_" + kind] = now
        if self.cfg["waechter"].get("ton") and dev.connection == "verbunden":
            asyncio.get_event_loop().create_task(dev.play_alarm(10, 1))
        ort = self.cfg.get("ort") or "Sense"
        await self.push(f"{ort} – {dev.name}: Unruhe im Haus", text, 5, ["rotating_light"])

    async def on_measurement(self, dev):
        w = self.cfg["waechter"]
        if not self.armed() or not w.get("laerm", True) or not dev.wanted():
            dev.noise_over = 0
            return
        n = (dev.last or {}).get("laerm")
        b = self.noise_baseline(dev)
        if b.get("lernt") or not isinstance(n, (int, float)):
            return
        if n >= b["grenze"]:
            dev.noise_over += 1
        else:
            dev.noise_over = 0
            return
        if n >= b["grenze"] + 10 or dev.noise_over >= 2:
            await self.intrusion_alarm(dev, "laerm", f"Ungewöhnlich laut: {n} dB (sonst etwa {b['normal']} dB, "
                                                     f"Grenze {b['grenze']} dB). Jemand im Haus, oder schlägt eine "
                                                     f"Tür oder ein Fenster im Wind?")

    async def on_movement(self, dev):
        w = self.cfg["waechter"]
        if not self.armed() or not w.get("bewegung", True) or not dev.wanted():
            return
        rate = self.movement_rate(dev)
        if rate < 3:
            await self.intrusion_alarm(dev, "bewegung", "Der Sense wurde bewegt oder erschüttert – sonst liegt er "
                                                         "ruhig. Jemand im Haus, oder eine Tür zugeschlagen?")
            return
        # If the Sense often "moves" by itself (vibrations), only report movement together with noise
        b = self.noise_baseline(dev)
        recent = [p.get("laerm") for p in dev.history if time.time() - p["t"] < 180]
        if not b.get("lernt") and any(isinstance(x, (int, float)) and x >= b["grenze"] for x in recent):
            await self.intrusion_alarm(dev, "bewegung", "Bewegung und Lärm zugleich – jemand im Haus?")
        else:
            dev.add_log(f"Alarmanlage: Bewegung im üblichen Rahmen (sonst {rate:.0f}× am Tag) – kein Alarm")

    def rules(self, dev, now):
        """Returns {rule: (active, alert text, all-clear text)}; hysteresis prevents flapping."""
        a = self.cfg["alarme"]
        de = lambda x: f"{x:g}".replace(".", ",")
        out = {}
        L = dev.last if dev.last_ts else None
        prev = lambda k: dev.alerts.get(k, {}).get("aktiv", False)
        if L and a.get("temperatur_min") is not None and L.get("temperatur") is not None:
            lim, t = float(a["temperatur_min"]), L["temperatur"]
            active = t < lim if not prev("kalt") else t < lim + 1
            out["kalt"] = (active, f"Nur {de(t)} °C (Grenze {de(lim)} °C) – läuft die Heizung?",
                           f"Temperatur wieder bei {de(t)} °C")
        if L and a.get("temperatur_max") is not None and L.get("temperatur") is not None:
            lim, t = float(a["temperatur_max"]), L["temperatur"]
            active = t > lim if not prev("warm") else t > lim - 1
            out["warm"] = (active, f"{de(t)} °C (Grenze {de(lim)} °C) – zu warm",
                           f"Temperatur wieder bei {de(t)} °C")
        if L and a.get("luftfeuchte_max") is not None and L.get("luftfeuchte") is not None:
            lim, h = float(a["luftfeuchte_max"]), L["luftfeuchte"]
            active = h > lim if not prev("feucht") else h > lim - 3
            out["feucht"] = (active, f"Luftfeuchtigkeit {de(h)} % (Grenze {de(lim)} %) – Feuchtigkeit oder Wasser?",
                             f"Luftfeuchtigkeit wieder bei {de(h)} %")
        if a.get("funkstille_minuten"):
            since = dev.last_ts or dev.started
            mins = (now - since) / 60
            active = mins > float(a["funkstille_minuten"])
            last = dt.datetime.fromtimestamp(since).strftime("%d.%m. %H:%M")
            dur = f"{mins:.0f} min" if mins < 120 else f"{mins / 60:.1f} h".replace(".", ",")
            out["funkstille"] = (active, f"Seit {dur} keine Messung (letzte {last}) – "
                                         f"Strom, WLAN, Raspberry Pi oder Sense ausgefallen?",
                                 "Messungen kommen wieder an")
        if a.get("batterie_min") is not None and dev.battery is not None:
            lim = float(a["batterie_min"])
            active = dev.battery <= lim if not prev("batterie") else dev.battery < lim + 5
            out["batterie"] = (active, f"Batterie nur noch {dev.battery} % – bitte laden",
                               f"Batterie wieder bei {dev.battery} %")
        if a.get("batterie_abfall") and dev.battery is not None:
            # A Sense normally loses a few percent per week. Losing this much within 48 h means something
            # drains it (e.g. a sensor left in real-time mode, or a failing battery).
            lim, drop = float(a["batterie_abfall"]), dev.battery_drop(48)
            active = drop >= lim if not prev("batterie_schnell") else drop >= lim / 2
            out["batterie_schnell"] = (active, f"Batterie sinkt ungewöhnlich schnell: {drop} Prozentpunkte in 48 Stunden, "
                                               f"jetzt {dev.battery} %",
                                       f"Batterie sinkt nicht mehr ungewöhnlich schnell (jetzt {dev.battery} %)")
        return out

    async def check(self):
        if not self.cfg["alarme"].get("aktiv", True):
            return
        now = time.time()
        remind = float(self.cfg["alarme"].get("erinnerung_stunden") or 0) * 3600
        ort = self.cfg.get("ort") or "Sense"
        for dev in list(self.hub.devices.values()):
            if not dev.wanted():              # ignored (not pinned) devices raise no alerts
                dev.alerts = {}
                continue
            for rule, (active, text, ok_text) in self.rules(dev, now).items():
                st = dev.alerts.setdefault(rule, {"aktiv": False, "seit": None, "gesendet": 0, "text": ""})
                st["text"] = text
                prio = 3 if rule.startswith("batterie") else 5
                tag = {"kalt": "snowflake", "warm": "fire", "feucht": "droplet",
                       "funkstille": "warning", "batterie": "battery", "batterie_schnell": "battery"}[rule]
                if active and not st["aktiv"]:
                    st.update(aktiv=True, seit=dt.datetime.now().strftime("%d.%m. %H:%M"), gesendet=now)
                    dev.add_log(f"ALARM: {text}")
                    await self.push(f"{ort} – {dev.name}: Alarm", text, prio, [tag])
                elif active and remind and now - st["gesendet"] > remind:
                    st["gesendet"] = now
                    await self.push(f"{ort} – {dev.name}: weiterhin Alarm", f"seit {st['seit']}: {text}", prio, [tag])
                elif not active and st["aktiv"]:
                    st.update(aktiv=False)
                    dev.add_log(f"Entwarnung: {ok_text}")
                    await self.push(f"{ort} – {dev.name}: Entwarnung", f"{ok_text} (Alarm seit {st['seit']})",
                                    2, ["white_check_mark"])

    def heartbeat(self):
        url = self.cfg.get("lebenszeichen_url")
        if not url:
            return None
        lim = float(self.cfg["alarme"].get("funkstille_minuten") or 120) * 60
        fresh = any(d.last_ts and time.time() - d.last_ts < lim for d in self.hub.devices.values() if d.wanted())
        if not fresh:
            return "übersprungen (keine aktuellen Messungen)"   # the service notices the missing ping
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                return f"OK (HTTP {r.status})"
        except Exception as e:
            return f"fehlgeschlagen: {e}"

    async def run(self):
        await asyncio.sleep(30)          # give the connections time first
        last_beat = 0
        while True:
            try:
                if self.enabled:
                    await self.check()
                if time.time() - last_beat > 300:
                    last_beat = time.time()
                    res = await asyncio.to_thread(self.heartbeat)
                    if res:
                        self.last_heartbeat = f"{dt.datetime.now():%H:%M} {res}"
            except Exception as e:
                print(f"Alarmprüfung fehlgeschlagen: {e!r}")
            await asyncio.sleep(60)

    def update_config(self, req):
        c = self.cfg
        if "ort" in req:
            c["ort"] = str(req["ort"])[:40]
        if "lebenszeichen_url" in req:
            c["lebenszeichen_url"] = str(req["lebenszeichen_url"]).strip()
        for k in ("server", "thema", "token"):
            if k in req.get("ntfy", {}):
                v = str(req["ntfy"][k]).strip()
                if k == "token" and v == "••••":
                    continue             # unchanged
                c["ntfy"][k] = v
        for k in DEFAULT_CONFIG["alarme"]:
            if k in req.get("alarme", {}):
                v = req["alarme"][k]
                if k == "aktiv":
                    c["alarme"][k] = bool(v)
                else:
                    c["alarme"][k] = None if v in ("", None) else float(v)
        save_config(c)
        return "Alarm-Einstellungen gespeichert ✓"

    def to_json(self):
        n = dict(self.cfg["ntfy"])
        n["token"] = "••••" if n.get("token") else ""
        return {"ort": self.cfg.get("ort"), "ntfy": n, "alarme": self.cfg["alarme"], "log": list(self.log)[-30:],
                "waechter": self.cfg["waechter"],
                "lebenszeichen_url": self.cfg.get("lebenszeichen_url", ""), "lebenszeichen": self.last_heartbeat}


# --------------------------------------------------------------------------- web server

def parse_hex(s: str) -> bytes:
    s = (s or "").replace(" ", "").replace(":", "")
    return bytes.fromhex(s) if s else b""


def trusted_peer(ip):
    """Your own devices in the Tailscale network (100.64.0.0/10, fd7a:115c:a1e0::/48) and the machine
    itself need no password: Tailscale has already authenticated them with your account."""
    import ipaddress
    try:
        a = ipaddress.ip_address((ip or "").split("%")[0])
    except ValueError:
        return False
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    if a.is_loopback:
        return True
    if a.version == 4:
        return a in ipaddress.ip_network("100.64.0.0/10")
    return a in ipaddress.ip_network("fd7a:115c:a1e0::/48")


async def http_server(hub: Hub, port: int, host="127.0.0.1", password=None, trust_tailscale=True):
    html_path = os.path.join(BASE_DIR, "sense_app.html")
    import hmac

    def authorized(headers):
        if not password:
            return True
        h = headers.get("authorization", "")
        if not h.lower().startswith("basic "):
            return False
        try:
            user_pw = base64.b64decode(h[6:]).decode("utf-8", "replace")
        except Exception:
            return False
        return hmac.compare_digest(user_pw.split(":", 1)[-1].encode(), password.encode())

    async def api(method, path, req):
        if method == "GET" and path.startswith("/api/state"):
            return hub.to_json()
        if path == "/api/alerts/config" and method == "POST":
            return {"result": hub.alerter.update_config(req)}
        if path == "/api/waechter" and method == "POST":
            w = hub.alerter.cfg["waechter"]
            for k in ("scharf", "laerm", "bewegung", "ton"):
                if k in req:
                    w[k] = bool(req[k])
            save_config(hub.alerter.cfg)
            for d in hub.devices.values():
                d.noise_over = 0
            if "scharf" in req:
                msg = "Alarmanlage scharf – meldet ungewöhnlichen Lärm und Bewegung" if w["scharf"] else "Alarmanlage aus"
                hub.alerter.note(msg)
            else:
                msg = "Gespeichert"
            return {"result": msg}
        if path == "/api/alerts/test" and method == "POST":
            ort = hub.alerter.cfg.get("ort") or "Sense"
            return {"result": await hub.alerter.push(f"{ort}: Test", "Test-Nachricht von der MicroBot Sense App ✓",
                                                     3, ["test_tube"])}
        dev = hub.devices.get(req.get("id"))
        if dev is None:
            return {"error": "unbekanntes Gerät"}
        if path == "/api/command":
            ep = int(str(req.get("endpoint", "")).replace("0x", ""), 16)
            return {"result": await dev.send_command(ep, parse_hex(req.get("body", "")))}
        if path == "/api/beep":
            return {"result": await dev.send_command(EP_REVEAL)}
        if path == "/api/battery":
            return {"result": await dev.send_command(EP_BATTERY)}
        if path == "/api/alarm":
            return {"result": await dev.play_alarm(req.get("seconds", 3), req.get("melody", 1))}
        if path == "/api/noise":
            return {"result": await dev.set_switch("laerm", EP_NOISE, bool(req.get("on")))}
        if path == "/api/sync":
            return {"result": await dev.sync_now()}
        if path == "/api/waechter/quittieren":
            dev.intrusion = None
            return {"result": "Hinweis gelöscht"}
        if path == "/api/sensitivity":
            return {"result": await dev.set_sensitivity(req.get("percent", 80))}
        if path == "/api/repair_movement":
            return {"result": await dev.repair_movement()}
        if path == "/api/forget":
            return {"result": await hub.forget(dev.address)}
        if path == "/api/mode":
            key = req.get("mode")
            if key != "eigene" and key not in MODES:
                return {"error": "unbekannte Stufe"}
            return {"result": await dev.set_mode(key, req.get("seconds"))}
        if path == "/api/chem":
            return {"result": await dev.set_switch("chem", EP_CHEM, bool(req.get("on")))}
        if path == "/api/pair":
            return {"result": await dev.start_pairing()}
        if path == "/api/rename":
            return {"result": hub.rename(dev.address, req.get("name"))}
        if path == "/api/fixed":
            return {"result": hub.set_fixed(dev.address, req.get("on"))}
        return None

    async def handle(reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin1").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            body = b""
            if int(headers.get("content-length", "0") or 0):
                body = await reader.readexactly(int(headers["content-length"]))

            status, ctype = 200, "application/json"
            peer = (writer.get_extra_info("peername") or ("",))[0]
            if not (trust_tailscale and trusted_peer(peer)) and not authorized(headers):
                writer.write(b'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="MicroBot Sense"\r\n'
                             b"Content-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            extra_headers = ""
            if method == "GET" and path.startswith("/api/csv"):
                from urllib.parse import urlsplit, parse_qs
                q = parse_qs(urlsplit(path).query)
                dev = hub.devices.get((q.get("id") or [""])[0])
                payload = csv_download(dev) if dev else None
                if payload is None:
                    status, payload = 404, b"Keine Messdaten vorhanden."
                    ctype = "text/plain; charset=utf-8"
                else:
                    ctype = "text/csv; charset=utf-8"
                    fname = f"sense_{safe_name(dev.name)}_{dt.datetime.now():%Y-%m-%d}.csv"
                    extra_headers = f'Content-Disposition: attachment; filename="{fname}"\r\n'
            elif method == "GET" and path in ("/", "/index.html"):
                with open(html_path, "rb") as f:
                    payload = f.read()
                ctype = "text/html; charset=utf-8"
            else:
                res = await api(method, path, json.loads(body or b"{}") if method == "POST" else {})
                if res is None:
                    status, res = 404, {"error": "not found"}
                payload = json.dumps(res).encode()
            writer.write(f"HTTP/1.1 {status} OK\r\nContent-Type: {ctype}\r\n{extra_headers}"
                         f"Content-Length: {len(payload)}\r\nCache-Control: no-store\r\n"
                         f"Connection: close\r\n\r\n".encode() + payload)
            await writer.drain()
        except Exception as e:
            try:
                msg = json.dumps({"error": repr(e)}).encode()
                writer.write(b"HTTP/1.1 500 ERR\r\nContent-Type: application/json\r\nContent-Length: "
                             + str(len(msg)).encode() + b"\r\nConnection: close\r\n\r\n" + msg)
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()

    try:
        server = await asyncio.start_server(handle, host, port)
    except OSError:
        print(f"Port {port} ist belegt – läuft die App schon? Beenden mit:  pkill -f sense_app.py")
        raise SystemExit(1)
    where = f"http://localhost:{port}" if host in ("127.0.0.1", "localhost") else \
        f"http://<IP-dieses-Rechners>:{port}  (alle Netzwerke, {'mit' if password else 'OHNE'} Passwort)"
    print(f"MicroBot Sense App {APP_VERSION} – Anzeige: {where}")
    if host not in ("127.0.0.1", "localhost") and not password:
        print("WARNUNG: Die Oberfläche ist ohne Passwort im Netzwerk erreichbar. Empfohlen: --password ...")
    async with server:
        await server.serve_forever()


_LOCK = None


def single_instance():
    """Prevents two instances from running at once (they would fight over the devices)."""
    global _LOCK
    try:
        import fcntl
    except ImportError:          # Windows: no lock, the port check is enough
        return True
    _LOCK = open(os.path.join(BASE_DIR, ".sense_app.lock"), "w")
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    _LOCK.write(str(os.getpid()))
    _LOCK.flush()
    return True


async def main():
    ap = argparse.ArgumentParser(description="MicroBot Sense App")
    ap.add_argument("addresses", nargs="*", help="BLE addresses / CoreBluetooth UUIDs (default: scan automatically)")
    ap.add_argument("--port", type=int, default=PORT_DEFAULT)
    ap.add_argument("--demo", action="store_true", help="no hardware: two simulated devices")
    ap.add_argument("--no-scan", action="store_true", help="only use known/given devices, do not scan")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 = reachable from the network / Tailscale (set --password then)")
    ap.add_argument("--password", default=os.environ.get("SENSE_PASSWORD"),
                    help="password for the web UI (or environment variable SENSE_PASSWORD)")
    ap.add_argument("--always-password", action="store_true",
                    help="ask for the password from Tailscale peers too (default: no password over Tailscale)")
    ap.add_argument("--headless", action="store_true", help="gateway mode for a Raspberry Pi: no browser, logs to stdout")
    ap.add_argument("--no-alerts", action="store_true", help="do not send push alerts")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(line_buffering=True)   # flush output so it shows up in the system log right away
    except AttributeError:
        pass
    if a.headless:
        a.no_browser = True

    if not a.demo:
        try:
            import bleak  # noqa: F401
        except ImportError:
            print("Das Bluetooth-Paket 'bleak' fehlt in diesem Python (" + sys.executable + ").\n"
                  "Entweder die Umgebung aktivieren, in der es installiert ist (z. B.  source venv/bin/activate),\n"
                  "oder installieren mit:  python3 -m pip install bleak")
            return
    if not a.demo and not single_instance():
        print("Die App läuft bereits (anderes Terminalfenster?). Beenden mit:  pkill -f sense_app.py")
        return
    hub = Hub(demo=a.demo)
    hub.alerter = Alerter(hub, enabled=not a.no_alerts)
    jobs = [http_server(hub, a.port, a.host, a.password, not a.always_password), hub.alerter.run()]
    if a.demo:
        hub.add("DEMO-A1", "Wohnzimmer", demo={"paired": True, "mac": bytes.fromhex("a4c1385e7d10"), "offset": 0})
        hub.add("DEMO-B2", "Schlafzimmer", demo={"paired": False, "mac": bytes.fromhex("a4c1385e2b33"), "offset": -3})
    else:
        for addr in a.addresses:
            hub.add(addr)
        for addr in list(hub.known):
            hub.add(addr)
        hub.discover_new = not a.no_scan
        jobs.append(hub.discover_forever())
    if not a.no_browser:
        import webbrowser
        asyncio.get_running_loop().call_later(1.0, webbrowser.open, f"http://localhost:{a.port}")
    if a.headless:
        print("Gateway-Betrieb: läuft ohne Browser weiter. Alarme:",
              "AUS" if a.no_alerts else (hub.alerter.cfg["ntfy"]["thema"] and "an (ntfy)" or "noch kein ntfy-Thema"))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    import traceback

    async def guard(name, coro, fatal=False):
        """Restarts a crashed background job and prints the traceback instead of exiting silently;
        only the web server is fatal."""
        while True:
            try:
                return await coro
            except (asyncio.CancelledError, SystemExit):
                raise
            except Exception:
                print(f"\nFehler in {name}:")
                traceback.print_exc()
                if fatal:
                    stop.set()
                    return
                print(f"{name} startet in 15 Sekunden neu.")
                await asyncio.sleep(15)
                coro = {"Alarmen": hub.alerter.run, "Gerätesuche": hub.discover_forever}[name]()

    names = ["Anzeige", "Alarmen"] + (["Gerätesuche"] if len(jobs) > 2 else [])
    running = asyncio.gather(*[guard(n, j, fatal=(n == "Anzeige")) for n, j in zip(names, jobs)])
    stopper = asyncio.create_task(stop.wait())
    await asyncio.wait([running, stopper], return_when=asyncio.FIRST_COMPLETED)
    print("Beende – trenne Bluetooth-Verbindungen …")
    for t in hub.tasks:
        t.cancel()
    running.cancel()
    running.add_done_callback(lambda f: f.cancelled() or f.exception())
    try:
        await asyncio.wait_for(asyncio.gather(*hub.tasks, return_exceptions=True), 8)
    except asyncio.TimeoutError:
        pass
    await hub.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBeendet.")
