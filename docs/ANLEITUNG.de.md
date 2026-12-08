# MicroBot Sense im Wochenendhaus – Einrichtung

Ziel: Ein Raspberry Pi im Wochenendhaus liest den Sense per Bluetooth aus, schickt bei Problemen
eine Push-Nachricht aufs Handy und zeigt das Dashboard von überall.

```
Sense ──Bluetooth──► Raspberry Pi ──WLAN/Internet──► Handy (ntfy-Push) + Browser (Tailscale)
```

## Was du brauchst

- **Raspberry Pi** mit eingebautem Bluetooth: Pi 3B+, 4, 5 oder Zero 2 W
- Netzteil und microSD-Karte (ab 8 GB)
- Den **Sense am USB-Netzteil** – im Dauerbetrieb nicht auf den Akku verlassen
- Pi und Sense höchstens ein paar Meter auseinander, möglichst ohne dicke Wände dazwischen

## 1. Raspberry Pi vorbereiten (zuhause)

1. Mit dem **Raspberry Pi Imager** „Raspberry Pi OS Lite (64-bit)“ auf die Karte schreiben.
2. Im Imager unter *Einstellungen bearbeiten*:
   - Hostname: `sense-gateway`
   - Benutzername und Passwort festlegen
   - **WLAN des Wochenendhauses** eintragen (Name + Passwort)
   - SSH aktivieren
3. Zum Testen kannst du zuhause zusätzlich dein Heim-WLAN nutzen – oder den Pi per Kabel anschließen.

## 2. App installieren

Vom Mac aus die Dateien auf den Pi kopieren (`<benutzer>` = dein Pi-Benutzername):

```
ssh <benutzer>@sense-gateway.local "mkdir -p ~/sense"
scp sense_app.py sense_app.html install.sh <benutzer>@sense-gateway.local:~/sense/
ssh <benutzer>@sense-gateway.local
cd ~/sense && bash install.sh
```

Das Skript installiert Bluetooth und Python, fragt nach einem **Passwort für die Weboberfläche**
und richtet den Autostart ein. Danach läuft die App dauerhaft und startet nach Stromausfall von selbst.

**Nicht** die `sense_geraete.json` vom Mac mitkopieren – auf dem Pi heißen die Geräte anders
(MAC-Adresse statt Mac-UUID). Der Pi findet den Sense selbst.

Prüfen, ob er den Sense findet:

```
journalctl -u sense -f
```

## 3. Dashboard öffnen

Im selben WLAN: `http://sense-gateway.local:8765` (Benutzername egal, dein Passwort).

- Steht beim Sense **„angemeldet“**: alles gut.
- Steht dort **„nicht gekoppelt“**: Sense zurücksetzen (USB an, ab, Knopf – bis die LED blau ist),
  im Dashboard auf **Koppeln** klicken und den Knopf am Sense drücken, sobald er in der angezeigten Farbe blinkt.

Dann eine **Leistungsstufe** wählen. Für die Überwachung reicht:
- **Sparsam** (alle 5 min) – oder **Extrem sparsam** (alle 10 min).
  CO2 ist bei beiden aus; Temperatur und Luftfeuchte werden immer gemessen.

## 4. Push-Alarme aufs Handy (ntfy)

1. App **ntfy** installieren (App Store / Google Play, kostenlos, kein Konto nötig).
2. Ein **Thema** ausdenken, das niemand erraten kann, z. B. `sense-haus-x8f3m2qz`.
   (Themen auf ntfy.sh sind öffentlich – wer den Namen kennt, kann mitlesen.)
3. In der ntfy-App: **+** → Thema eintragen → abonnieren.
4. Im Dashboard unter **„Alarme & Push-Benachrichtigung“** dasselbe Thema eintragen, Grenzwerte prüfen,
   **Speichern**, dann **Test-Nachricht senden**. Sie muss auf dem Handy ankommen.

Voreingestellte Alarme (alle im Dashboard änderbar):

| Alarm | Standard | Bedeutung |
|---|---|---|
| Temperatur unter | 8 °C | Heizung ausgefallen? |
| Luftfeuchte über | 75 % | Feuchtigkeit / Wasser? |
| Funkstille nach | 120 min | Sense sendet nicht mehr |
| Batterie unter | 20 % | Sense laden |
| Erinnerung | alle 12 h | solange ein Alarm besteht |

Wenn der Wert wieder normal ist, kommt eine **Entwarnung**.

## 5. Wenn der Pi selbst ausfällt (Lebenszeichen)

Fällt im Haus Strom oder WLAN aus, kann der Pi keine Nachricht mehr schicken. Dafür:

1. Kostenloses Konto bei **healthchecks.io** anlegen, neuen Check erstellen:
   *Period* 15 Minuten, *Grace* 30 Minuten.
2. Die **Ping-URL** (`https://hc-ping.com/…`) im Dashboard unter *Lebenszeichen-URL* eintragen und speichern.
3. Bei healthchecks.io festlegen, wie du benachrichtigt wirst (z. B. E-Mail oder ntfy).

Der Pi meldet sich alle 5 Minuten – aber nur, solange auch Messungen vom Sense ankommen.
Bleibt das aus, meldet healthchecks.io sich bei dir.

## 6. Dashboard von zuhause (Tailscale)

Tailscale ist ein kostenloses privates Netz zwischen deinen Geräten – keine Portfreigabe am Router nötig.

Auf dem Pi:

```
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Den angezeigten Link öffnen und mit deinem Konto anmelden. Dann Tailscale auch auf **Mac und Handy**
installieren und mit demselben Konto anmelden. Danach von überall: `http://sense-gateway:8765`

## 7. Vor dem Abreisen testen

- [ ] Test-Push kommt auf dem Handy an
- [ ] Dashboard übers Handy **mit mobilen Daten** (WLAN aus) erreichbar
- [ ] Leistungsstufe gewählt, Messungen kommen regelmäßig („Letzte Messung vor … min“)
- [ ] Optional: Lebenszeichen eingerichtet und bei healthchecks.io „up“
- [ ] Sense hängt am USB-Netzteil

## Nützliche Befehle auf dem Pi

| Was | Befehl |
|---|---|
| Läuft die App? | `sudo systemctl status sense` |
| Live-Protokoll | `journalctl -u sense -f` |
| Neu starten | `sudo systemctl restart sense` |
| Neue App-Version | Dateien per `scp` ersetzen, dann `sudo systemctl restart sense` |
| Passwort ändern | `sudo nano /etc/sense.env`, dann neu starten |

Die Messwerte liegen als CSV im Ordner `~/sense` (eine Datei pro Sense) und überstehen Neustarts.

## Wenn der Pi keinen Sense findet

- `rfkill list` – steht bei Bluetooth „Soft blocked: yes“: `sudo rfkill unblock bluetooth`, dann `sudo systemctl restart bluetooth sense`.
- Die App auf dem Mac beenden – ein Sense hält nur eine Verbindung.
- Einmal kurz den Knopf am Sense drücken, dann ist er sofort wach.
- `bluetoothctl info <MAC>` – steht dort „Connected: yes“, obwohl die App „sucht“, hängt eine alte Verbindung: `bluetoothctl disconnect <MAC>`. Ab Version 0.11 macht die App das selbst.

## Nur einen bestimmten Sense verwenden

Unter „Technik und Einstellungen“ beim gewünschten Sense „Fest zuordnen“ anhaken. Dann verbindet sich der Pi nur noch mit fest zugeordneten Sense, andere in der Nähe werden ignoriert und lösen keine Alarme aus. Haken wieder weg = alle gefundenen Sense werden verwendet.

## Passwort

Ab Version 0.12 fragt das Dashboard **über Tailscale nicht mehr nach dem Passwort**: Deine Geräte sind dort
schon über dein Tailscale-Konto angemeldet. Das Passwort gilt weiter für alle anderen, z. B. jemanden im WLAN
des Wochenendhauses. Wer es auch über Tailscale verlangen will, ergänzt in `/etc/systemd/system/sense.service`
bei `ExecStart` die Option `--always-password`.

## Alarmanlage

Der Schalter oben rechts macht die Alarmanlage scharf. Dann meldet das Handy (über ntfy):
- **ungewöhnlichen Lärm** – die Grenze lernt die App selbst aus den letzten 7 Tagen, bevorzugt aus Zeiten, in denen
  die Anlage scharf und das Haus leer war. Sie braucht mindestens 100 Lärm-Messungen, vorher meldet sie keinen Lärm.
- **Bewegung oder Erschütterung des Sense** – sofort, solange er sich sonst kaum bewegt (unter 3× am Tag).
  Bewegt er sich öfter von selbst, meldet sie Bewegung nur zusammen mit Lärm.

Pro Art höchstens eine Nachricht in 30 Minuten. Vor dem Ankommen im Haus über das Handy unscharf schalten.
Voraussetzung: Lärmsensor an (Stufe „Normal“ oder „Sparsam“).
