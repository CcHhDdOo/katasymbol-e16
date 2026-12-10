# katasymbol-e16

Print labels on a **Katasymbol / SUPVAN E16** Bluetooth label printer from Linux,
without the phone app. Optional **Home Assistant** integration with a dashboard card
(text field, live preview, history, QR code, battery level) and voice-assistant script.

*Deutsch: siehe unten.*

![Dashboard card: text and QR fields, preview, print button, history, battery](docs/screenshot.png)

## Features

- Text labels with 1–3 lines, font size fitted automatically
- Label length fixed (20–100 mm) or "fit to text"
- QR code (link, text, Wi‑Fi …) left of the text, or on its own
- Status: battery voltage/percentage, cover open, no roll, …
- Read/set the printer's auto power-off time
- PNG preview without printing

## Requirements

- Linux with BlueZ (Bluetooth Classic). The printer is used over **RFCOMM channel 1**;
  no pairing is needed. (BLE does not work for printing.)
- Python 3.9+, `liblzma.so.5` (xz, present on practically every Linux), and
  `pip install -r requirements.txt` (Pillow, segno)
- Font DejaVu Sans Bold (`fonts-dejavu-core`), or put `DejaVuSans-Bold.ttf` next to the script

Find the printer's address with `bluetoothctl scan on` — it shows up with a name like `T0105A…`.

## Usage

```bash
export ETIKETT_ADRESSE=AA:BB:CC:DD:EE:FF     # or pass --adresse every time
./etikett.py --status                        # battery, roll, power-off time
./etikett.py "Keller" "Weihnachtsdeko"        # two lines
./etikett.py --text "Gewürze Küche oben links" --zeilen 2 --laenge -1
./etikett.py "WLAN" --qr "WIFI:T:WPA;S:MyNetwork;P:secret;;"
./etikett.py "Test" --vorschau               # only writes vorschau.png
./etikett.py --abschaltzeit 1800             # auto power-off after 30 min (factory: 600 s)
```

| Option | Meaning |
|---|---|
| `zeilen …` / `--text "a\|b"` | text, one argument per line / lines separated by `\|` |
| `--zeilen N` | force 1–3 lines (words are redistributed) |
| `--laenge MM` | label length in mm; `-1` = fit to text; default = length reported by the roll |
| `--qr TEXT` | QR code left of the text (up to ~80 characters fit on the 12 mm tape) |
| `--dichte 1–7` | print density (default 4) |
| `--vorschau [--ausgabe FILE]` | write a PNG preview instead of printing |
| `--status [--json]` | printer status, battery, roll |
| `--test` | also print a frame and a diagonal (alignment check) |
| `--debug` | log the protocol to stderr |

## Home Assistant

See [`homeassistant/`](homeassistant/):

- `etikettendrucker.yaml` – a package with helpers, shell commands, scripts, automations
  and a battery sensor. Instructions are at the top of the file.
- `dashboard-abschnitt.yaml` – the dashboard section shown in the screenshot.

Home Assistant runs `etikett.py` itself (`shell_command`), so the machine running HA needs
Bluetooth. In the official Docker container Python, Pillow and liblzma are already there;
copy `etikett.py`, `DejaVuSans-Bold.ttf` and the `segno` package folder to `/config/etikett/`.
The container needs `network_mode: host` and access to BlueZ (`/run/dbus` mounted).

The script `script.etikett_drucken` is written for an LLM conversation agent ("print a label
saying …"): its description tells the agent to read the text back and only print after the
user confirms.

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

Other Katasymbol/SUPVAN models may use the same flow, but only the E16 has been tested.

---

## Deutsch

Druckt Etiketten auf dem Katasymbol/SUPVAN E16 unter Linux per Bluetooth, ohne App.
Adresse des Druckers mit `--adresse` oder der Umgebungsvariable `ETIKETT_ADRESSE` angeben,
dann z. B. `./etikett.py "Keller" "Weihnachtsdeko"`. Alle Optionen: `./etikett.py --help`.
Für Home Assistant liegt im Ordner `homeassistant/` ein fertiges Paket samt Dashboard-Abschnitt
(Textfeld, Vorschau, Verlauf, QR-Code, Akkustand).

## License

MIT
