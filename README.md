# katasymbol-e16

Print labels on **Katasymbol / SUPVAN E16, E10 and T50M Pro** Bluetooth label printers from Linux,
without the phone app. Optional **Home Assistant** integration with a dashboard card
(text field, live preview, history, QR code, battery level) and voice-assistant script,
plus a **phone print page** for printing on the go (phone ↔ printer via Bluetooth, phone ↔ server via VPN).

*Deutsch: siehe unten.*

![Dashboard card: text and QR fields, preview, print button, history, battery](docs/screenshot.png)

## Features

- Text labels with 1–3 lines, font size fitted automatically
- Label length fixed (20–100 mm) or "fit to text"
- QR code (link, text, Wi‑Fi …) left of the text, or on its own
- Status: battery voltage/percentage, cover open, no roll, …
- Read/set the printer's auto power-off time
- PNG preview without printing
- Models: E16 (tested with three units), E10 (`--modell E10`) and T50M Pro (`--modell T50`, 50×80 mm labels)
- Several printers in `drucker.json`: pick one by name or by the colour of the tape loaded (`--drucker gelb`);
  the preview is drawn on the tape colour, and the loaded colour can be changed after swapping tapes

## Requirements

- Linux with BlueZ (Bluetooth Classic). The printer is used over **RFCOMM channel 1**;
  no pairing is needed. (BLE does not work for printing.)
- Python 3.9+, `liblzma.so.5` (xz, present on practically every Linux), and
  `pip install -r requirements.txt` (Pillow, segno)
- Font DejaVu Sans Bold (`fonts-dejavu-core`), or put `DejaVuSans-Bold.ttf` next to the script

Find the printer's address with `bluetoothctl scan on` — it shows up with a name like `T0105A…`.

## Printers (`drucker.json`)

Copy `drucker.beispiel.json` to `drucker.json` next to the script and enter your printers:
name, model (`E16`, `E10`, `T50`), Bluetooth address, housing colour and the tape colour
currently loaded. The first entry is the default.

```bash
./etikett.py --liste                          # list printers (JSON)
./etikett.py --drucker gelb "Keller"          # print on the printer with yellow tape
./etikett.py --drucker "E10 blau" --band rot  # tape swapped: remember the new colour (band.json)
```

## Usage

```bash
export ETIKETT_ADRESSE=AA:BB:CC:DD:EE:FF     # or pass --adresse every time
./etikett.py --status                        # battery, roll, power-off time
./etikett.py "Keller" "Weihnachtsdeko"        # two lines
./etikett.py --text "Gewürze Küche oben links" --zeilen 2 --laenge -1
./etikett.py "WLAN" --qr "WIFI:T:WPA;S:MyNetwork;P:secret;;"
./etikett.py "Test" --vorschau               # only writes vorschau.png
./etikett.py --abschaltzeit 1800             # auto power-off after 30 min (factory: 600 s)
./etikett.py --modell E10 "Keller"            # print on an E10
```

| Option | Meaning |
|---|---|
| `zeilen …` / `--text "a\|b"` | text, one argument per line / lines separated by `\|` |
| `--zeilen N` | force 1–3 lines (words are redistributed) |
| `--laenge MM` | label length in mm; `-1` = fit to text; default = length reported by the roll |
| `--qr TEXT` | QR code left of the text (up to ~80 characters fit on the 12 mm tape) |
| `--schrift NAME` | font family (see Fonts) |
| `--stil A,B` | style options, e.g. `Fett,Kursiv` |
| `--symbol NAME` | icon left of the text |
| `--datum VORSATZ` / `--tage N` | add a date line |
| `--nummer 1-8` | numbered series |
| `--dichte 1–7` | print density (default 4) |
| `--vorschau [--ausgabe FILE]` | write a PNG preview instead of printing |
| `--status [--json]` | printer status, battery, roll |
| `--test` | also print a frame and a diagonal (alignment check) |
| `--drucker NAME\|FARBE` | printer from `drucker.json`, by name or tape colour |
| `--band FARBE` | with `--drucker`: remember the tape colour now loaded |
| `--modell E16\|E10\|T50` | printer model (default: from `drucker.json`, else E16) |
| `--debug` | log the protocol to stderr |

## Home Assistant

See [`homeassistant/`](homeassistant/):

- `etikettendrucker.yaml` – a package with helpers, shell commands, scripts, automations
  and a battery sensor. Instructions are at the top of the file.
- `dashboard-abschnitt.yaml` – the dashboard section shown in the screenshot, plus a printer
  selector and a tape-colour selector (after swapping tapes).

Home Assistant runs `etikett.py` itself (`shell_command`), so the machine running HA needs
Bluetooth. In the official Docker container Python, Pillow and liblzma are already there;
copy `etikett.py`, `drucker.json`, `DejaVuSans-Bold.ttf` and the `segno` package folder to `/config/etikett/`.
If the phone print page runs on the same machine, point both at the same `drucker.json`/`band.json`
(e.g. symlinks), so a tape colour changed on the phone also shows up in Home Assistant.
The container needs `network_mode: host` and access to BlueZ (`/run/dbus` mounted).

The script `script.etikett_drucken` is written for an LLM conversation agent ("print a label
saying …"): its description tells the agent to read the text back and only print after the
user confirms.

## Fonts and style

`--schrift NAME` picks a font family: Standard (Nimbus Sans), DIN (D-DIN), Serifen (DejaVu Serif),
Schreibmaschine (DejaVu Sans Mono), Rund (URW Gothic), Schreibschrift (Dancing Script), Kinderschrift (Comic Neue).
`--stil` adds comma-separated options (default `Fett`): Großbuchstaben, Fett, Kursiv, Schmal, Breit,
Spiegelverkehrt (to stick behind glass), Negativ (white on black), Rahmen (border). Real bold/italic/condensed
cuts are used where the family has them, otherwise they are imitated (outline, slant, horizontal scaling).
Both are selectable on the phone page (checkboxes) and in Home Assistant (`input_boolean.etikett_stil_*`).

All fonts are free (OFL/GPL). Install them or copy the files into `schriften/` next to the script:
`fonts-urw-base35`, `fonts-dejavu-core`, `fonts-dancingscript`, `fonts-comic-neue` (Debian/Ubuntu packages) and
D-DIN from https://github.com/amcchord/datto-d-din (D-DIN, -Bold, -Italic, Condensed, Condensed-Bold `.otf`).
`--schriften` lists the families found. For Home Assistant copy the files into `/config/etikett/schriften/`
(the container has no system fonts).

## Symbol, date, numbering

* `--symbol NAME` puts an icon left of the text (above it on the T50): a German name from the built-in list
  (Schneeflocke, Achtung, Strom, Kiste, Kabel, Besteck, Medizin, Geschenk …) or any Material Design Icons name
  (`mdi:snowflake`). Needs `materialdesignicons-webfont.ttf` and `mdi.json` in `schriften/`:
  get the font from https://github.com/Templarian/MaterialDesign-Webfont (`fonts/`) and build the name list with
  `python3 -c "import re,json;c=open('materialdesignicons.css').read();json.dump({n:int(x,16) for n,x in re.findall(r'\\.mdi-([a-z0-9-]+)::before\\s*\\{\\s*content:\\s*\"\\\\([0-9A-F]+)\"',c)},open('mdi.json','w'))"`.
* `--datum VORSATZ` adds today's date as a line, e.g. `--datum Eingefroren` → "Eingefroren 15.12.26";
  `--datum ""` = date only; `--tage 90` adds days (e.g. `--datum "Haltbar bis" --tage 90`).
* `--nummer 1-8` prints a numbered series (max. 50); `#` in the text marks where the number goes
  (`--text "Kiste #" --nummer 01-20`), otherwise it is appended. All labels get the same length.

## Printing from a phone (no Wi‑Fi needed)

`etikett_handy.py` serves a small web page (`handy/index.html`). Chrome on Android
connects to the printer over Bluetooth (Web Serial, SPP) and only relays bytes over a
WebSocket; the print flow itself runs on the server in `etikett.py`. So the phone only
needs a VPN (e.g. Tailscale) to the server, not the same Wi‑Fi.

```bash
pip install aiohttp
./etikett_handy.py                         # listens on 127.0.0.1:8197 (ETIKETT_HANDY_PORT)
tailscale serve --bg --https 8444 http://127.0.0.1:8197   # Web Serial needs HTTPS
```

On the phone:
- Pair the printer once in Android's Bluetooth settings (the vendor app also does this;
  Android's "Connect" button failing is normal).
- Chrome needs the app permissions **Nearby devices** and **Location**, otherwise the
  device chooser stays empty. Other browsers (e.g. Vanadium) and app WebViews don't offer Web Serial.
- Open the page, add the printer, pick the model, type the text, print.

## Protocol notes

The frame format is the one known from [heeen/supvan-cups](https://github.com/heeen/supvan-cups),
but the **E16 needs a different print flow** than the T50 series that project targets
(with the T50 flow the E16 only feeds a short blank piece). In short:

- Image is 96 dots across the tape (8 dots/mm, 12 bytes per column, content scaled to 88 dots)
- Data in buffers of 4000 bytes, max. 332 columns each, with a 14-byte header
  (page start/end flags, cut, density, material, column count, skipped leading columns)
- Each buffer is **LZMA-compressed separately** (dict 8192, lc 3, lp 0, pb 2, no end marker)
- Sequence: density `0xC9` → check `0x12` → wait until not busy → start `0x13` →
  paper back `0xBA` → per buffer: `0x5C` + 500-byte packets (each acknowledged) + `0x10`
- Status `0x11`: flag bytes 14–17, battery in mV at bytes 24–25
- Auto power-off: read `0x41` (seconds at bytes 22–23), set `0x42`

This was worked out by studying how the official app talks to the printer, for
interoperability. No code from the app is included in this repository.

**E10** (same 12 mm head) uses almost the same flow, with these differences:
- cut bits in the buffer header = 0 (with 1 the E10 feeds a second, blank label)
- after start `0x13`, wait until the status reports "printing"
- the E10 gives up if the data and `0x10` don't follow the start within roughly 3 s;
  keep round trips short (matters when relaying through a phone)
- content is kept 1 mm away from both label edges

**T50M Pro** (48 mm head, 384 dots) uses the flow known from supvan-cups (`T50PlusPrint`):
- buffers of 4096 bytes, max. 84 columns, 8-dot margins at both ends in the header,
  material bits in byte 1 bits 6–7, red density in byte 12
- up to 4 buffers LZMA-compressed together (≤ 4096 bytes); `0x10` carries the block
  length and a speed derived from the compressed size
- no density command, no paper back; wait for "printing" after start
- the column order is mirrored compared to the E16
- battery: two cells in series (~7.6 V)
- the last data-packet ack can arrive late; match replies by their command byte

Other Katasymbol/SUPVAN models may use the same flows, but only the E16, E10 and T50M Pro have been tested.

---

## Deutsch

Druckt Etiketten auf Katasymbol/SUPVAN E16, E10 und T50M Pro unter Linux per Bluetooth, ohne App.
Mehrere Drucker stehen in `drucker.json` (Vorlage `drucker.beispiel.json`) und lassen sich per Name oder
Bandfarbe wählen (`--drucker gelb`); nach einem Bandwechsel `--drucker NAME --band FARBE`.
Adresse des Druckers mit `--adresse` oder der Umgebungsvariable `ETIKETT_ADRESSE` angeben,
dann z. B. `./etikett.py "Keller" "Weihnachtsdeko"`. Alle Optionen: `./etikett.py --help`.
Für Home Assistant liegt im Ordner `homeassistant/` ein fertiges Paket samt Dashboard-Abschnitt
(Textfeld, Vorschau, Verlauf, QR-Code, Akkustand).
`etikett_handy.py` stellt eine Druckseite fürs Handy bereit: Chrome auf Android verbindet sich
per Bluetooth mit dem Drucker, der Server steuert über VPN – so geht das Drucken auch unterwegs ohne WLAN.

## License

MIT
