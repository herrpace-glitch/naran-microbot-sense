# MicroBot Sense Bluetooth protocol

Worked out from Bluetooth captures of a Sense with firmware **1.3.8** and from studying how the original
Android app talks to the device. Status: **confirmed** = tested on a real device, **probably** = name from
the original app, behaviour only partly seen.

All multi-byte numbers are little endian unless noted.

## Transport

| | |
|---|---|
| Advertised name | starts with `mibs` |
| Service | `0x1831` |
| Characteristic | `0x2A89` (`00002a89-0000-1000-8000-00805f9b34fb`), write with response + notify |
| Packet size | always 20 bytes |

Every message is one **header packet**, followed by `count` **data packets**.

### Header packet

| Offset | Size | Meaning |
|---|---|---|
| 0 | 2 | Message id, random, chosen by the sender. Responses reuse the id of the request. |
| 2 | 1 | Type: `00` request or response, `10` event (unsolicited, from the device) |
| 3 | 2 | Number of data packets that follow |
| 5 | 3 | "otp", zero from the app |
| 8 | 2 | Endpoint |
| 10 | 8 | Extra bytes (mostly zero; some events use them) |
| 18 | 2 | Magic: `de cd` from the app, `34 12` from the device |

### Data packet

| Offset | Size | Meaning |
|---|---|---|
| 0 | 2 | Message id (same as the header) |
| 2 | 1 | `1f` from the app, `0f` from the device (the low nibble `f` marks a data packet) |
| 3 | 1 | Sequence number 1, 2, …; `ff` marks the last packet |
| 4 | 16 | Payload, zero padded |

A message with no body has `count = 0` from the device. The app sends one empty data packet in that
case, which the device accepts.

## Session

1. Connect and subscribe to notifications on `0x2A89`.
2. **Log in:** request `0xFA00` with an empty body. The response body is:

   | Offset | Meaning |
   |---|---|
   | 0 | Status: `01` = paired with this app (logged in), `03` = not paired |
   | 1–6 | MAC address |
   | 7–8 | Model |
   | 11–13 | Firmware version, e.g. `01 03 08` = 1.3.8 |
   | 14 | Battery % |

   Without a successful login the device acknowledges commands below `0xFA00` but ignores them.
   An unpaired device drops the connection after about 10 seconds.

3. **Pair** (only on a factory-reset device; LED blue):
   - request `0xFA01` with the body `64` (ASCII `d`)
   - event `0xFA08` names the target colour: `03` yellow, `05` magenta, `06` cyan
   - the Sense now cycles through colours; the user presses its button while it shows the target colour
   - event `0xFA01` confirms; log in again with `0xFA00`

   A device that is still paired with another app answers with error `0a`. Reset it first: plug in USB,
   unplug it, press the button until the LED turns blue.

## System endpoints

| Endpoint | Direction | Meaning | Status |
|---|---|---|---|
| `0xFA00` | request | Log in, see above | confirmed |
| `0xFA01` | request / event | Pair, see above | confirmed |
| `0xFA02` | request | Probably "remove pairing". **Not tested on purpose**; the app blocks it. | unknown |
| `0xFA04` | request | Battery: body byte 0 = percent, bytes 4–5 a raw value | confirmed |
| `0xFA05` | request | Reveal: the Sense beeps and blinks | confirmed |
| `0xFA08` | event | Pairing colour | confirmed |
| `0xFA0A` | event | Status / error: byte 0 = `e0`, byte 1 = code (below) | confirmed |
| `0xFA0C` | event | Button pressed (`06`) | confirmed |

Error codes in `0xFA0A`:

| Code | Meaning |
|---|---|
| `04` | body too long |
| `08` | unknown endpoint |
| `0a` | already paired (reset first) |
| `0d` | body missing or wrong |
| `13` | not logged in |

## Sense endpoints

| Endpoint | Name in the original app | Body | Status |
|---|---|---|---|
| `0x0000` | `get_measure` | empty. Measures now; the result arrives about 2 s later as event `0x0002`. Sometimes nothing arrives; then setting the timer briefly to 5 s works. | confirmed |
| `0x0001` | `timer_setting` | 2 × uint16 seconds: interval while moving, interval while still | confirmed |
| `0x0002` | `movement_sensitivity` | **uint16**, 3…255, higher = less sensitive. Factory default 51 (`33 00`). See the warning below. | confirmed |
| `0x0003` | `chemical_setting` | 2 bytes: state, mode. On: `02 01` (forced, normal). Off: `00 01`. State 0 off / 1 on / 2 forced; mode 0 low power / 1 normal / 2 fast. | confirmed |
| `0x0004` | `noise_setting` | `01 01` on, `00 00` off | confirmed |
| `0x0005` | `get_info` | empty; answers empty on firmware 1.3.8 | probably |
| `0x0006` | `play_piezo` | 2 bytes: duration in seconds, melody. Only melodies 1–3 make a sound. | confirmed |
| `0x0007` | `get_history` | empty; answers empty on firmware 1.3.8, even after 16 h offline | probably |
| `0x0008` | `get_usb_state` | empty | probably |

The device cannot report back whether the noise or CO2/VOC sensor is on, so the app remembers what it set.
The light and pressure sensors cannot be switched off.

### Warning: `0x0002` needs exactly two bytes

An empty or one-byte body on `0x0002` sets the movement threshold to 0. From then on the Sense reports
"moving" all the time. Writing a proper two-byte value (e.g. `33 00`) fixes it; so does letting the battery
run empty. `sense_app.py` refuses any other length.

The original app shows sensitivity as a slider from 0 to 100 %. The value it writes is
`max(3, round(255 − 2.55 × percent))`.

## Device events

| Endpoint | Meaning |
|---|---|
| `0x0000` | Measurement after a button press (payload below) |
| `0x0001` | Movement: byte 0 `01` = being moved, `00` = still again. Sent at once, independent of the timer. |
| `0x0002` | Timed measurement, or the answer to `get_measure` (payload below) |

### Measurement payload (16 bytes)

| Offset | Size | Meaning |
|---|---|---|
| 0 | 1 | Temperature in °C, signed |
| 1 | 1 | Relative humidity in % |
| 2 | 1 | Movement: 0 still, 1 moving |
| 3 | 2 | Illuminance in lux |
| 5 | 1 | Noise in dB. Uncalibrated and peak-like; only meaningful while the noise sensor is on. |
| 6 | 4 | Air pressure; divide by 25600 for hPa |
| 10 | 1 | Probably CO2 mode |
| 11 | 1 | Probably "calibrating" |
| 12 | 2 | CO2 in ppm. `0` = sensor warming up, `400` = start value, not a real reading yet |
| 14 | 2 | TVOC in ppb |

Example: `16 2f 00 0f 00 54 00 f0 8b 01 01 02 00 00 00 00` → 22 °C, 47 %, still, 15 lx, 84 dB,
`0x018bf000 / 25600` = 1013.6 hPa, CO2 warming up.

## Rating words

The original app labels readings with words. Its thresholds, used by the dashboard as well:

| Reading | Words (upper bound inclusive) |
|---|---|
| Temperature °C | ≤ 0 frost, ≤ 10 cold, ≤ 19.4 cool, ≤ 27.5 warm, above hot |
| Humidity % | ≤ 19.9 far too dry, ≤ 29.9 dry, ≤ 39.9 a bit dry, ≤ 59.9 comfortable, ≤ 79.9 humid, above too humid |
| Light lx | < 1 no light, ≤ 20 almost dark, ≤ 50 dark, ≤ 100 some light, ≤ 150 normal, ≤ 250 good, ≤ 500 very good, ≤ 10 000 very bright, above extremely bright |
| Noise dB | ≤ 35 very quiet, ≤ 45 quiet, ≤ 60 normal, ≤ 75 loud, ≤ 95 very loud, above "rock band" |
| CO2 ppm | ≤ 450 very good, ≤ 700 good, ≤ 1000 okay, ≤ 2000 bad, ≤ 3000 dangerous, above get out |
| TVOC ppb | ≤ 79 good, ≤ 200 slightly polluted, ≤ 400 polluted, ≤ 1200 harmful, above get out |

## Practical notes (Linux / BlueZ)

- BlueZ handles one operation at a time. Scanning while connecting fails with "Operation already in
  progress". Use one scanner and a lock around every connect.
- If a process dies while connected, BlueZ may keep the link. The Sense then stops advertising and seems
  to be gone. `bluetoothctl disconnect <address>` releases it.
- On a fresh Raspberry Pi OS, Bluetooth is often soft-blocked: `sudo rfkill unblock bluetooth`.
