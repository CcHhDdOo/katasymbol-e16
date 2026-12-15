#!/usr/bin/env python3
"""Print labels on Katasymbol / SUPVAN E16, E10 and T50M Pro label printers from Linux
(Bluetooth Classic, RFCOMM channel 1, no pairing needed).

Etiketten auf Katasymbol/SUPVAN E16, E10 und T50M Pro drucken.

The print protocol was re-implemented independently by studying how the
official Android app talks to the printer (interoperability). No code from
the app is included. Frame format/commands as also described in heeen/supvan-cups.

  etikett.py --adresse AA:BB:CC:DD:EE:FF --status
  etikett.py "Keller" --vorschau             nur Vorschau-PNG, nicht drucken
  etikett.py "Keller" "Weihnachten"          drucken (jede Angabe = eine Zeile)
  etikett.py --drucker gelb "Keller"         Drucker aus drucker.json (Name oder Bandfarbe)

Drucker stehen in drucker.json (siehe drucker.beispiel.json); alternativ --adresse/--modell
oder die Umgebungsvariable ETIKETT_ADRESSE.
"""
import argparse, ctypes, json, os, re, socket, struct, sys, time
from PIL import Image, ImageDraw, ImageFont

ADRESSE = os.environ.get("ETIKETT_ADRESSE", "")
DPMM = 8                 # 203 dpi
KOPF = 96                # Druckkopf quer zum Band: 96 Punkte = 12 mm (fMaxDotValue)
BPL = KOPF // 8          # 12 Bytes pro Spalte (mPerLineByte)
PUF_LAENGE = 4000        # mBufLength
MAX_SPALTEN = 332        # MAX_COLUMN_PER_BUF
NACHLAUF_MM = 1           # Leerraum am Ende (Richtung Messer)
INHALT_HOEHE = 88        # App skaliert den Inhalt auf 88 Punkte Höhe
_HIER = os.path.dirname(os.path.realpath(__file__))
SCHRIFT = next((f for f in (os.environ.get("ETIKETT_SCHRIFT", ""),
                            os.path.join(_HIER, "DejaVuSans-Bold.ttf"),
                            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                            "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
                            "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf") if f and os.path.exists(f)), None)
DEBUG = False

# Modelle (printingProcess der App): E16 = T16Print, E10 = T15Print.
# Unterschiede E10: kein Schnitt-Bit, Datenpaket am Stück statt 4×128 Bytes,
# nach START warten, bis der Drucker „druckt“ meldet.
MODELLE = {
    "E16": {"schnitt": 1, "geteilt": True,  "start_warten": False, "vorlauf_mm": 0, "rand_rechts_mm": 0},
    # E10: T15Print.transfer teilt, wenn der BT-Name ein „E“ enthält (T0088E…).
    # Befehl 0x16 liefert nur den internen Namen „T10“, daher fest „geteilt“.
    # Schnitt 0 (getestet 11.12.2026): mit 1 schiebt der E10 ein zweites Etikett nach.
    # vorlauf_mm / rand_rechts_mm: Inhalt 1 mm weiter von den Etikett-Rändern weg
    # (das Bild wird dafür um beides kürzer gerechnet, siehe bild_laenge).
    "E10": {"schnitt": 0, "geteilt": True, "start_warten": True, "vorlauf_mm": 1, "rand_rechts_mm": 1},
    # T50M Pro: eigener Ablauf (T50PlusPrint, wie heeen/supvan-cups), 48-mm-Kopf, siehe _drucken_t50.
    "T50": {"schnitt": 0, "geteilt": False, "start_warten": True, "vorlauf_mm": 0, "rand_rechts_mm": 0},
}

# Befehle
CHECK_DEVICE, INQUIRY_STA, START_PRINT, STOP_PRINT = 0x12, 0x11, 0x13, 0x14
RD_DEV_NAME = 0x16
READ_POWER_OFF, SET_POWER_OFF = 0x41, 0x42
BUF_FULL, NEXT_ZIPPEDBULK, PAPER_BACK, DENSITY, RETURN_MAT = 0x10, 0x5C, 0xBA, 0xC9, 0x30


def akku_aus_antwort(r):
    """Akku aus der Statusantwort: Bytes 24/25 = Spannung in mV (wie die App).
    Prozent grob nach der Stufen-Einteilung der App (3,7/3,8/3,9/3,95 V)."""
    if len(r) < 26:
        return {}
    v = (r[24] | r[25] << 8) / 1000
    zellen = 2 if v > 5.5 else 1          # T50M Pro: zwei Zellen in Reihe
    v_zelle = v / zellen
    punkte = [(3.6, 0), (3.7, 10), (3.8, 35), (3.9, 60), (3.95, 75), (4.1, 100)]
    if v_zelle <= punkte[0][0]:
        pr = 0
    elif v_zelle >= punkte[-1][0]:
        pr = 100
    else:
        for (v1, p1), (v2, p2) in zip(punkte, punkte[1:]):
            if v1 <= v_zelle <= v2:
                pr = round(p1 + (p2 - p1) * (v_zelle - v1) / (v2 - v1))
                break
    return {"akku_v": round(v, 2), "akku_prozent": pr}


def _cmd(c, a=0, b=None):
    k = bytearray(16)
    k[0:8] = bytes([0x7E, 0x5A, 0x0C, 0, 0x10, 0x01, 0xAA, c])
    k[11] = 1
    if b is None:
        k[12:14] = struct.pack("<H", a & 0xFFFF)
    else:
        k[12:16] = struct.pack("<HH", a & 0xFFFF, b & 0xFFFF)
    s = sum(k[10:16]); k[8] = s & 255; k[9] = (s >> 8) & 255
    return bytes(k)


def _log(*x):
    if DEBUG:
        print(*x, file=sys.stderr)


class BtVerbindung:
    """Direkte RFCOMM-Verbindung von diesem Rechner aus."""
    def __init__(self, adresse=None):
        adresse = adresse or ADRESSE
        if not adresse:
            raise ValueError("Bluetooth-Adresse fehlt: drucker.json anlegen, --adresse AA:BB:CC:DD:EE:FF oder ETIKETT_ADRESSE setzen")
        for versuch in range(3):
            self.s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
            self.s.settimeout(10)
            try:
                self.s.connect((adresse, 1))
                return
            except OSError as e:
                self.s.close()
                if versuch == 2:
                    raise ConnectionError(f"Drucker nicht erreichbar ({e}) – eingeschaltet?") from e
                time.sleep(3)

    def close(self):
        self.s.close()

    def senden(self, daten, pause=0.0):
        if pause:
            time.sleep(pause)
        self.s.sendall(daten)

    def leeren(self):
        self.s.setblocking(False)
        try:
            while self.s.recv(1024):
                pass
        except (BlockingIOError, socket.timeout, OSError):
            pass

    def lesen(self, warte=4.0):
        self.s.settimeout(warte)
        try:
            d = bytearray(self.s.recv(512))
        except socket.timeout:
            return b""
        self.s.settimeout(0.05)
        try:
            d += self.s.recv(512)
        except socket.timeout:
            pass
        return bytes(d)


class Drucker:
    """Druckablauf; die Verbindung (t) ist austauschbar: BtVerbindung oder
    die Handy-Weiterleitung aus etikett_handy.py."""
    def __init__(self, adresse=None, verbindung=None, modell="E16"):
        if modell not in MODELLE:
            raise ValueError(f"Modell {modell} wird (noch) nicht unterstützt")
        self.modell, self.m = modell, MODELLE[modell]
        self.t = verbindung or BtVerbindung(adresse)

    def close(self):
        self.t.close()

    # ---- Transport ----
    def _leeren(self):
        self.t.leeren()

    def _lesen(self, warte=4.0):
        return self.t.lesen(warte)

    def _antwort(self, c, warte=4.0):
        """Antwortrahmen zum Befehl c; verspätete Antworten früherer Befehle
        (z. B. die letzte Paketbestätigung beim T50) werden übersprungen."""
        puf, ende = b"", time.monotonic() + warte
        while True:
            rest = ende - time.monotonic()
            if rest <= 0:
                return puf
            neu = self._lesen(rest if not puf else min(rest, 1.0))
            if not neu:
                return puf
            puf += neu
            i = 0
            while (i := puf.find(b"\x7e\x5a", i)) >= 0 and i + 4 <= len(puf):
                n = (puf[i + 2] | puf[i + 3] << 8) + 4
                rahmen = puf[i:i + n]
                if len(rahmen) == n and n > 7 and rahmen[7] == c:
                    return rahmen
                i += 1

    def befehl(self, c, a=0, b=None):
        for _ in range(2):
            self._leeren()
            self.t.senden(_cmd(c, a, b))
            r = self._antwort(c)
            if c != INQUIRY_STA:
                _log(f"TX {c:02x} {a} {b if b is not None else ''} -> RX {r.hex()}")
            if r or c not in (INQUIRY_STA, CHECK_DEVICE, RETURN_MAT):
                return r
        return r

    # ---- Abfragen ----
    def geraetename(self):
        """Bluetooth-Name aus dem Drucker lesen (Befehl 0x16), z. B. „T0088E…“."""
        r = self.befehl(RD_DEV_NAME)
        if len(r) < 9 or r[7] != RD_DEV_NAME:
            return None
        m = re.search(rb"T\d{4}[0-9A-Z]{4,}", r)
        return m.group().decode() if m else None

    def status(self):
        r = self.befehl(INQUIRY_STA)
        if len(r) < 20 or r[7] != INQUIRY_STA:
            return None
        b0, b1, b2, b3 = r[14:18]
        if r[14:18] != getattr(self, "_letzt", None):
            self._letzt = r[14:18]
            _log(f"  STATUS {r[14:18].hex()} (bytes 14-17)  voll: {r.hex()}")
        return {
            "puffer_voll": bool(b0 & 1), "etikett_fehler": bool(b0 & 2),
            "rolle_leer": bool(b0 & 4), "akku_schwach": bool(b0 & 0x40),
            "beschaeftigt": bool(b1 & 4), "kopf_heiss": bool(b1 & 8),
            "deckel_offen": bool(b2 & 8), "druckt": bool(b2 & 0x40),
            "keine_rolle": bool(b3 & 1),
            **akku_aus_antwort(r),
        }

    def material(self):
        r = self.befehl(RETURN_MAT)
        if len(r) < 47 or r[7] != RETURN_MAT:
            return None
        return {"breite_mm": r[40], "laenge_mm": r[41], "luecke": r[42],
                "rest": int.from_bytes(r[43:47], "little")}

    def abschaltzeit(self, sekunden=None):
        """Automatische Abschaltung lesen bzw. setzen (Sekunden, Werkseinstellung 600)."""
        if sekunden is not None:
            self.befehl(SET_POWER_OFF, sekunden)
        r = self.befehl(READ_POWER_OFF)
        return (r[22] | r[23] << 8) if len(r) > 23 and r[7] == READ_POWER_OFF else None

    # ---- Druck (T16Print.doPrint) ----
    def drucken(self, spalten, dichte=4):
        """spalten: je BPL Bytes (T50: 48), eine pro 1/8 mm Bandlänge."""
        if self.modell == "T50":
            return self._drucken_t50(spalten, dichte)
        if self.m["geteilt"] is None:
            name = self.geraetename() or ""
            self.geteilt = "E" in name[1:]
            _log(f"Gerätename {name!r} -> Datenpakete {'geteilt' if self.geteilt else 'am Stück'}")
        else:
            self.geteilt = self.m["geteilt"]
        spalten = [bytes(BPL)] * (self.m.get("vorlauf_mm", 0) * DPMM) + list(spalten)
        puffer, zurueck = _puffer(spalten, dichte, self.m["schnitt"])
        bloecke = [_lzma(p) for p in puffer]
        _log(f"{len(spalten)} Spalten -> {len(puffer)} Puffer, komprimiert {[len(b) for b in bloecke]}, zurück {zurueck}")

        self.t.senden(_cmd(DENSITY, int((((dichte - 1) / 10) + 0.8) * 100)))
        self._lesen(1.0)
        if not self.befehl(CHECK_DEVICE):
            raise RuntimeError("Drucker antwortet nicht")
        st = None
        for _ in range(60):
            time.sleep(0.1)
            st = self.status()
            if st is None:
                raise RuntimeError("Statusabfrage fehlgeschlagen")
            if st["druckt"]:
                self.befehl(STOP_PRINT)
            if not st["beschaeftigt"]:
                break
        for k in ("etikett_fehler", "rolle_leer", "deckel_offen", "keine_rolle"):
            if st[k]:
                raise RuntimeError(f"Drucker meldet: {k}")

        if not self.befehl(START_PRINT, 0):
            raise RuntimeError("Druckstart fehlgeschlagen")
        if self.m["start_warten"]:                       # T15Print: bis 2 s auf „druckt“
            for _ in range(20):
                time.sleep(0.1)
                st = self.status()
                if st and st["druckt"]:
                    break
            else:
                raise RuntimeError("Drucker hat nicht mit dem Druck begonnen")
        self.befehl(PAPER_BACK, zurueck)

        offen = list(bloecke)
        while offen:
            time.sleep(0.02)
            st = self.status()
            if st is None:
                raise RuntimeError("Statusabfrage fehlgeschlagen")
            if any(st[k] for k in ("etikett_fehler", "rolle_leer", "deckel_offen", "keine_rolle")):
                self.befehl(STOP_PRINT)
                raise RuntimeError(f"Drucker meldet Fehler: {st}")
            if not st["beschaeftigt"] and not st["druckt"]:
                raise RuntimeError("Drucker hat den Druck vorzeitig beendet")
            if st["puffer_voll"]:
                continue
            self._uebertragen(offen.pop(0))

        for _ in range(100):
            time.sleep(0.1)
            st = self.status()
            if st is None or (not st["druckt"] and not st["beschaeftigt"]):
                break

    # ---- T50M Pro (T50PlusPrint.doPrint) ----
    def _warten(self, bedingung, sekunden, was, takt=0.1):
        ende = time.monotonic() + sekunden
        while True:
            st = self.status()
            if st is None:
                raise RuntimeError("Statusabfrage fehlgeschlagen")
            for k in ("etikett_fehler", "rolle_leer", "deckel_offen", "keine_rolle"):
                if st[k]:
                    raise RuntimeError(f"Drucker meldet: {k} (beim Warten auf {was})")
            if bedingung(st):
                return st
            if time.monotonic() > ende:
                raise RuntimeError(f"Zeitüberschreitung beim Warten auf {was}")
            time.sleep(takt)

    def _drucken_t50(self, spalten, dichte):
        bloecke, tempo = _t50_bloecke(_t50_puffer(spalten, dichte))
        _log(f"T50: {len(spalten)} Spalten -> Blöcke {[(len(z), n) for z, n in bloecke]}, Tempo {tempo}")
        if not self.befehl(CHECK_DEVICE):
            raise RuntimeError("Drucker antwortet nicht")
        self._warten(lambda st: not st["beschaeftigt"] and not st["druckt"], 6, "Bereitschaft")
        if not self.befehl(START_PRINT, 0):
            raise RuntimeError("Druckstart fehlgeschlagen")
        self._warten(lambda st: st["druckt"], 6, "Druckbeginn")
        for z, _ in bloecke:
            try:
                self._warten(lambda st: not st["puffer_voll"], 15, "freien Puffer", 0.02)
            except RuntimeError:
                self.befehl(STOP_PRINT)
                raise
            n = (len(z) + 499) // 500
            if not self.befehl(NEXT_ZIPPEDBULK, 512, n):
                raise RuntimeError("Übertragungsstart ohne Antwort")
            for i in range(n):
                p = bytearray(506)
                p[0:2] = b"\xAA\xBB"; p[4] = i; p[5] = n
                stueck = z[i * 500:(i + 1) * 500]
                p[6:6 + len(stueck)] = stueck
                q = sum(p[4:506]); p[2] = q & 255; p[3] = (q >> 8) & 255
                self._leeren()
                self.t.senden(bytes([0x7E, 0x5A, 0xFC, 0x01, 0x10, 0x02]) + bytes(p))
                if i < n - 1:                    # letzte Bestätigung kommt spät – nicht warten
                    r = self._lesen()
                    if not r:
                        raise RuntimeError(f"Datenpaket {i + 1} nicht bestätigt")
            time.sleep(0.02)
            self._leeren()
            if not self.befehl(BUF_FULL, len(z), tempo):
                raise RuntimeError("BUF_FULL ohne Antwort")
        st = self._warten(lambda st: not st["druckt"] and not st["beschaeftigt"], 30, "Druckende")
        if st["puffer_voll"]:
            raise RuntimeError("Drucker hat mit Daten im Puffer aufgehört – Etikett unvollständig")

    def _uebertragen(self, z):
        """T16Print.transfer: DMA-Start, 500-Byte-Pakete (jedes bestätigt), BUF_FULL."""
        n = (len(z) + 499) // 500
        if not self.befehl(NEXT_ZIPPEDBULK, 512, n):
            raise RuntimeError("Übertragungsstart ohne Antwort")
        for i in range(n):
            p = bytearray(506)
            p[0:2] = b"\xAA\xBB"; p[4] = i; p[5] = n
            stueck = z[i * 500:(i + 1) * 500]
            p[6:6 + len(stueck)] = stueck
            s = sum(p[4:506]); p[2] = s & 255; p[3] = (s >> 8) & 255
            rahmen = bytes([0x7E, 0x5A, 0xFC, 0x01, 0x10, 0x02]) + bytes(p)
            self._leeren()
            if self.geteilt:
                for j in range(4):
                    self.t.senden(rahmen[j * 128:(j + 1) * 128], 0.05 if j else 0.0)
            else:
                self.t.senden(rahmen)
            r = self._lesen()
            _log(f"  Paket {i + 1}/{n} -> {r.hex()}")
            if not r:
                raise RuntimeError(f"Datenpaket {i + 1} nicht bestätigt")
        time.sleep(0.05)
        if not self.befehl(BUF_FULL, 0):
            raise RuntimeError("BUF_FULL ohne Antwort")


# ---------- Puffer (T16Print.initLZMAData) ----------
def _puffer(spalten, dichte, schnitt=1):
    gesamt = len(spalten)
    # führende Leerspalten (max. 48) überspringen, Papier entsprechend zurückziehen
    i = 0
    while i < 48 and not any(spalten[i]):
        i += 1
    if i > 0:
        i -= 1
    nz = min(i, 47)
    zurueck = 0 if nz >= 47 else 48 - nz

    aus, pos, links = [], nz, gesamt - nz
    while pos < gesamt:
        erst = not aus
        b = bytearray(PUF_LAENGE)
        if links > MAX_SPALTEN:
            n, ende = MAX_SPALTEN, False
        else:
            n, ende = links, True
        links -= n
        b0 = (2 if erst else 0) | (4 if ende else 0) | (8 if ende else 0)
        b0 |= (schnitt & 7) << 4                # Cut (E16: 1 = nach dem Etikett schneiden)
        b1 = (dichte << 2) | (1 << 4)           # Nodu, Mat (toByteArray(4))
        b[2], b[3] = b0 & 0xFF, b1 & 0xFF
        b[4:6] = struct.pack("<H", n)
        b[6] = BPL
        b[8], b[10] = 1, 1
        b[12] = nz if erst else 0
        daten = b"".join(spalten[pos:pos + n])
        b[14:14 + len(daten)] = daten
        pos += n
        s = sum(b[2:14])
        for k in range(1, (n * BPL + 14) // 256 + 1):
            s += b[k * 256 - 1]
        b[0] = s & 255; b[1] = (s >> 8) & 255
        aus.append(bytes(b))
    return aus, zurueck


# ---------- T50M Pro: Puffer (4096 Bytes, Ränder 8 Punkte) und Blöcke ----------
T50_KOPF, T50_BPL, T50_PUF, T50_RAND = 384, 48, 4096, 8
T50_MAX_SPALTEN = 4074 // T50_BPL           # 84 Spalten je Puffer
_T50_TEMPO = [(3000, 10), (2800, 15), (2500, 20), (2000, 25), (1500, 40), (1000, 45), (500, 55)]


def _t50_puffer(spalten, dichte):
    gesamt = len(spalten)
    nutz = max(1, gesamt - 2 * T50_RAND)
    stuecke, start = [], 0
    while start < nutz:
        n = min(T50_MAX_SPALTEN, nutz - start)
        stuecke.append((start, n)); start += n
    aus = []
    for i, (start, n) in enumerate(stuecke):
        letzt = i == len(stuecke) - 1
        b = bytearray(T50_PUF)
        b[2] = (2 if i == 0 else 0) | (4 | 8 if letzt else 0)
        b[3] = ((dichte & 15) << 2) | (1 << 6)          # Nodu, Mat = 1 (Bits 6–7)
        b[4:6] = struct.pack("<H", n)
        b[6] = T50_BPL
        b[8:10] = struct.pack("<H", T50_RAND)
        b[10:12] = struct.pack("<H", T50_RAND)
        b[12] = dichte & 15
        daten = b"".join(spalten[T50_RAND + start:T50_RAND + start + n])
        b[14:14 + len(daten)] = daten
        ende = min(n * T50_BPL + 14, T50_PUF)
        q = sum(b[2:14]) + sum(b[k] for k in range(255, ende, 256))
        b[0:2] = struct.pack("<H", q & 0xFFFF)
        aus.append(bytes(b))
    return aus


def _t50_bloecke(puffer):
    """Bis zu 4 Puffer zusammen komprimieren, solange ≤ 4096 Bytes; Tempo nach Datenmenge."""
    bloecke, tempo, rest = [], 60, list(puffer)
    while rest:
        n = min(4, len(rest))
        while True:
            z = _lzma(b"".join(rest[:n]))
            if len(z) <= T50_PUF:
                break
            if n == 1:
                raise RuntimeError("Druckbild zu dicht für einen Puffer")
            n -= 1
        je = len(z) // n
        tempo = min(tempo, next((t for m, t in _T50_TEMPO if je > m), 60))
        bloecke.append((z, n)); rest = rest[n:]
    return bloecke, tempo


def t50_spalten(img):
    """Bild 384 Punkte breit (Kopf), Höhe = Bandlänge: je Bildzeile eine Spalte, Bits LSB-first."""
    assert img.size[0] == T50_KOPF
    umkehr = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))
    roh = img.convert("1").tobytes().translate(umkehr)
    return [roh[k:k + T50_BPL] for k in range(0, len(roh), T50_BPL)]


def bild_t50(zeilen, laenge_mm, breite_mm=50, test=False, qr=None, schrift=None):
    """Querformat auf dem 48-mm-Kopf: Text läuft entlang des Bandes; Rückgabe schon gedreht
    (Breite = Kopf, Höhe = Bandlänge)."""
    st = stil(schrift)
    L = laenge_mm * DPMM
    H = min(T50_KOPF, breite_mm * DPMM)
    rand = 3 * DPMM
    img = Image.new("1", (L, T50_KOPF), 0)
    oben = (T50_KOPF - H) // 2
    d = ImageDraw.Draw(img)
    if test:
        d.rectangle([T50_RAND, oben + rand // 2, L - 1 - T50_RAND, oben + H - 1 - rand // 2], outline=1, width=3)
        d.line([T50_RAND, oben + rand // 2, L - 1 - T50_RAND, oben + H - 1 - rand // 2], fill=1, width=3)
    x0 = rand
    if qr:
        import segno
        q = segno.make(qr, error="m", micro=False, boost_error=True)
        m = [list(z) for z in q.matrix_iter(border=0)]
        s = (H - 2 * rand) // len(m)
        g = len(m) * s
        qx = rand if zeilen else (L - g) // 2
        qy = oben + (H - g) // 2
        for y, zeile in enumerate(m):
            for x, v in enumerate(zeile):
                if v:
                    d.rectangle([qx + x * s, qy + y * s, qx + x * s + s - 1, qy + y * s + s - 1], fill=1)
        x0 = qx + g + rand
    sb = None
    if st.symbol:                     # Symbol über dem Text (Gruppe mittig), ohne Text groß in der Mitte
        sb = symbol_bild(st.symbol, int((H - 2 * rand) * (0.38 if zeilen else 0.8)))
    if not zeilen and sb:
        sx, sy = x0 + (L - x0 - rand - sb.width) // 2, oben + (H - sb.height) // 2
        img.paste(1, (sx, sy, sx + sb.width, sy + sb.height), sb)
    if zeilen:
        platz_b = L - x0 - rand
        luecke = rand // 2
        t = _text_bild(zeilen, platz_b, H - 2 * rand - (sb.height + luecke if sb else 0), st)
        gesamt = t.height + (sb.height + luecke if sb else 0)
        y = oben + (H - gesamt) // 2
        if sb:
            sx = x0 + (platz_b - sb.width) // 2
            img.paste(1, (sx, y, sx + sb.width, y + sb.height), sb)
            y += sb.height + luecke
        x = x0 + (platz_b - t.width) // 2
        img.paste(1, (x, y, x + t.width, y + t.height), t)
    img = _effekte(img, st, (rand // 2, oben + rand // 2, L - rand // 2, oben + H - rand // 2))
    # Der T50 legt die Spalten in umgekehrter Richtung ab als der E16 – sonst spiegelverkehrt.
    return img.transpose(Image.FLIP_LEFT_RIGHT).rotate(90, expand=True)


def druckbild(modell, zeilen, laenge_mm, test=False, qr=None, rolle=None, schrift=None):
    """(Bild fürs Druckwerk, Bild für die Vorschau im Querformat)."""
    if modell == "T50":
        img = bild_t50(zeilen, laenge_mm, (rolle or {}).get("breite_mm") or 50, test, qr, schrift)
        return img, img.rotate(-90, expand=True).transpose(Image.FLIP_LEFT_RIGHT)
    img = bild_aus_text(zeilen, bild_laenge(laenge_mm, modell), test, qr, schrift)
    return img, img


def druckspalten(modell, img):
    if modell == "T50":
        return t50_spalten(img)
    return spalten_aus_bild(img) + [bytes(BPL)] * (NACHLAUF_MM * DPMM)


# ---------- LZMA ohne Endmarke (LzmaUtils.LzmaEncode) ----------
class _LzmaOpt(ctypes.Structure):
    _fields_ = [("dict_size", ctypes.c_uint32), ("preset_dict", ctypes.c_void_p),
                ("preset_dict_size", ctypes.c_uint32), ("lc", ctypes.c_uint32),
                ("lp", ctypes.c_uint32), ("pb", ctypes.c_uint32), ("mode", ctypes.c_int),
                ("nice_len", ctypes.c_uint32), ("mf", ctypes.c_int), ("depth", ctypes.c_uint32),
                ("ext_flags", ctypes.c_uint32), ("ext_size_low", ctypes.c_uint32),
                ("ext_size_high", ctypes.c_uint32), ("_rest", ctypes.c_byte * 128)]

class _LzmaFilter(ctypes.Structure):
    _fields_ = [("id", ctypes.c_uint64), ("options", ctypes.c_void_p)]

class _LzmaStream(ctypes.Structure):
    _fields_ = [("next_in", ctypes.c_void_p), ("avail_in", ctypes.c_size_t),
                ("total_in", ctypes.c_uint64), ("next_out", ctypes.c_void_p),
                ("avail_out", ctypes.c_size_t), ("total_out", ctypes.c_uint64),
                ("_rest", ctypes.c_byte * 256)]

def _lzma(roh):
    """LZMA "alone": Header mit exakter Größe, ohne Endmarke
    (App: dict 8192, lc 3, lp 0, pb 2, fb 128, BT4, EndMarker=false)."""
    lib = ctypes.CDLL("liblzma.so.5")
    opt = _LzmaOpt()
    if lib.lzma_lzma_preset(ctypes.byref(opt), 6):
        raise RuntimeError("lzma preset")
    opt.dict_size, opt.lc, opt.lp, opt.pb, opt.nice_len, opt.ext_flags = 8192, 3, 0, 2, 128, 0
    filt = (_LzmaFilter * 2)((0x4000000000000002, ctypes.cast(ctypes.byref(opt), ctypes.c_void_p)),
                             (0xFFFFFFFFFFFFFFFF, None))
    st = _LzmaStream()
    if lib.lzma_raw_encoder(ctypes.byref(st), filt):
        raise RuntimeError("lzma_raw_encoder")
    ein = ctypes.create_string_buffer(roh, len(roh))
    aus = ctypes.create_string_buffer(len(roh) + 65536)
    st.next_in, st.avail_in = ctypes.addressof(ein), len(roh)
    st.next_out, st.avail_out = ctypes.addressof(aus), len(aus)
    ret = lib.lzma_code(ctypes.byref(st), 3)   # LZMA_FINISH
    n = len(aus) - st.avail_out
    lib.lzma_end(ctypes.byref(st))
    if ret != 1:                               # LZMA_STREAM_END
        raise RuntimeError(f"lzma_code {ret}")
    kopf = bytes([(2 * 5 + 0) * 9 + 3]) + struct.pack("<IQ", 8192, len(roh))
    return kopf + aus.raw[:n]


# ---------- Bild ----------
def zeilen_verteilen(zeilen, anzahl):
    """Text auf genau `anzahl` Zeilen verteilen (Wörter, möglichst gleich lang).
    anzahl 0 = so lassen, wie angegeben."""
    if not anzahl or len(zeilen) == anzahl:
        return zeilen
    woerter = " ".join(zeilen).split()
    if len(woerter) <= anzahl:
        return woerter
    from itertools import combinations
    beste = None
    for schnitte in combinations(range(1, len(woerter)), anzahl - 1):
        grenzen = (0,) + schnitte + (len(woerter),)
        teile = [" ".join(woerter[a:b]) for a, b in zip(grenzen, grenzen[1:])]
        wert = max(len(t) for t in teile)
        if beste is None or wert < beste[0]:
            beste = (wert, teile)
    return beste[1]


RAND = 2 * DPMM          # Rand links/rechts und Abstand QR–Text


def qr_matrix(inhalt):
    """QR-Code als (Liste von Zeilen mit 0/1, Punkte pro Modul). Fehler, wenn er nicht auf 11 mm passt."""
    import segno
    q = segno.make(inhalt, error="m", micro=False, boost_error=True)
    m = [list(z) for z in q.matrix_iter(border=0)]
    s = min(4, INHALT_HOEHE // len(m))
    if s < 2:
        raise ValueError(f"QR-Inhalt zu lang ({len(inhalt)} Zeichen) – höchstens etwa 80 Zeichen passen auf das Band.")
    return m, s


# ---------- Schriften und Stil ----------
# Familie -> Schnitte; Schlüssel aus "schmal", "fett", "kursiv" (in dieser Reihenfolge, "_" dazwischen)
# bzw. "normal". Fehlt ein Schnitt, wird er nachgebildet: fett = Kontur, kursiv = schräggestellt,
# schmal = waagrecht gestaucht. Gesucht wird in schriften/, neben dem Programm und in den System-Schriftordnern.
FAMILIEN = {
    "Standard": {"normal": "NimbusSans-Regular.otf", "fett": "NimbusSans-Bold.otf",
                 "kursiv": "NimbusSans-Italic.otf", "fett_kursiv": "NimbusSans-BoldItalic.otf",
                 "schmal": "NimbusSansNarrow-Regular.otf", "schmal_fett": "NimbusSansNarrow-Bold.otf",
                 "schmal_kursiv": "NimbusSansNarrow-Oblique.otf",
                 "schmal_fett_kursiv": "NimbusSansNarrow-BoldOblique.otf"},
    "DIN": {"normal": "D-DIN.otf", "fett": "D-DIN-Bold.otf", "kursiv": "D-DIN-Italic.otf",
            "schmal": "D-DINCondensed.otf", "schmal_fett": "D-DINCondensed-Bold.otf"},
    "Serifen": {"normal": "DejaVuSerif.ttf", "fett": "DejaVuSerif-Bold.ttf"},
    "Schreibmaschine": {"normal": "DejaVuSansMono.ttf", "fett": "DejaVuSansMono-Bold.ttf",
                        "kursiv": "DejaVuSansMono-Oblique.ttf", "fett_kursiv": "DejaVuSansMono-BoldOblique.ttf"},
    "Rund": {"normal": "URWGothic-Book.otf", "fett": "URWGothic-Demi.otf",
             "kursiv": "URWGothic-BookOblique.otf", "fett_kursiv": "URWGothic-DemiOblique.otf"},
    "Schreibschrift": {"normal": "DancingScript-Regular.otf", "fett": "DancingScript-Bold.otf"},
    "Kinderschrift": {"normal": "ComicNeue-Regular.otf", "fett": "ComicNeue-Bold.otf",
                      "kursiv": "ComicNeue-Italic.otf", "fett_kursiv": "ComicNeue-BoldItalic.otf"},
}
# Häkchen-Optionen (Name -> Beschreibung)
STILE = {"Großbuchstaben": "alles in Großbuchstaben", "Fett": "dicke Buchstaben", "Kursiv": "schräg",
         "Schmal": "schmale Buchstaben, mehr Text pro Länge", "Breit": "breite Buchstaben",
         "Spiegelverkehrt": "zum Ankleben hinter Glas", "Negativ": "weiße Schrift auf schwarzem Grund",
         "Rahmen": "Linie rundherum"}
_SCHRIFT_ORDNER = [os.path.join(_HIER, "schriften"), _HIER, "/usr/share/fonts",
                   os.path.expanduser("~/.fonts"), os.path.expanduser("~/.local/share/fonts")]
_datei_cache = {}


def _finde(datei):
    if datei not in _datei_cache:
        _datei_cache[datei] = None
        for ordner in _SCHRIFT_ORDNER:
            if os.path.isfile(os.path.join(ordner, datei)):
                _datei_cache[datei] = os.path.join(ordner, datei)
                break
            if ordner.startswith(("/usr", os.path.expanduser("~"))) and os.path.isdir(ordner):
                for wurzel, _, dateien in os.walk(ordner):
                    if datei in dateien:
                        _datei_cache[datei] = os.path.join(wurzel, datei)
                        break
                if _datei_cache[datei]:
                    break
    return _datei_cache[datei]


def schriften():
    """Namen der Schriftfamilien, die hier tatsächlich vorhanden sind."""
    return [n for n, sch in FAMILIEN.items() if _finde(sch["normal"]) or (n == "Standard" and SCHRIFT)]


class Stil:
    """Schriftfamilie plus Häkchen (Großbuchstaben, Fett, Kursiv, Schmal, Breit, Spiegelverkehrt, Negativ, Rahmen)."""

    def __init__(self, familie=None, optionen=(), symbol=None):
        self.symbol = symbol_name(symbol) if symbol else None
        familie = familie or "Standard"
        if isinstance(optionen, str):
            optionen = optionen.replace(";", ",").split(",")
        alt = {"schmal": ("Standard", ["Schmal"]), "plakat": ("Standard", ["Schmal"]), "comic": ("Kinderschrift", [])}
        if familie.lower() in alt:                       # Namen der früheren Schriftliste
            familie, extra = alt[familie.lower()]
            optionen = list(optionen) + extra
        self.familie = next((k for k in FAMILIEN if k.lower() == familie.lower()), None)
        if self.familie is None:
            raise ValueError(f"Unbekannte Schrift „{familie}“ – vorhanden: {', '.join(schriften())}")
        o = {x.strip().lower() for x in optionen if x and x.strip()}
        bekannt = {k.lower() for k in STILE}
        falsch = o - bekannt
        if falsch:
            raise ValueError(f"Unbekannte Option „{', '.join(sorted(falsch))}“ – möglich: {', '.join(STILE)}")
        self.gross, self.fett, self.kursiv = "großbuchstaben" in o, "fett" in o, "kursiv" in o
        self.schmal, self.breit = "schmal" in o and "breit" not in o, "breit" in o and "schmal" not in o
        self.spiegel, self.negativ, self.rahmen = "spiegelverkehrt" in o, "negativ" in o, "rahmen" in o

    def schnitt(self):
        """(Datei, Kontur nachbilden?, schräg nachbilden?, waagrechter Faktor)."""
        sch = FAMILIEN[self.familie]

        def key(schmal, fett, kursiv):
            return "_".join(t for t, an in (("schmal", schmal), ("fett", fett), ("kursiv", kursiv)) if an) or "normal"
        faktor = 1.35 if self.breit else 1.0
        for schmal in ([True, False] if self.schmal else [False]):
            for fett, kursiv in ((self.fett, self.kursiv), (self.fett, False), (False, self.kursiv), (False, False)):
                pfad = sch.get(key(schmal, fett, kursiv)) and _finde(sch[key(schmal, fett, kursiv)])
                if pfad:
                    if self.schmal and not schmal:
                        faktor = 0.75
                    return pfad, self.fett and not fett, self.kursiv and not kursiv, faktor
        if self.familie == "Standard" and SCHRIFT:      # Notbehelf: DejaVu Sans Bold
            return SCHRIFT, False, self.kursiv, 0.75 if self.schmal else faktor
        raise ValueError(f"Schrift „{self.familie}“ ({sch['normal']}) ist auf diesem Rechner nicht installiert")


def stil(schrift=None, optionen=(), symbol=None):
    """Stil aus Schriftname, Optionen und Symbol; ein vorhandener Stil wird durchgereicht."""
    return schrift if isinstance(schrift, Stil) else Stil(schrift, optionen, symbol)


# ---------- Symbole (Material Design Icons, wie in Home Assistant) ----------
# Auswahlliste mit deutschen Namen; jeder andere MDI-Name (z. B. "mdi:snowflake") geht auch.
SYMBOLE = {
    "Schneeflocke": "snowflake", "Tiefkühl": "fridge-industrial-outline", "Kühlschrank": "fridge-outline",
    "Besteck": "silverware-fork-knife", "Topf": "pot-steam-outline", "Glas": "glass-mug-variant",
    "Flasche": "bottle-wine-outline", "Kaffee": "coffee-outline", "Gewürz": "shaker-outline",
    "Apfel": "food-apple-outline", "Brot": "baguette", "Kuchen": "cake-variant-outline",
    "Medizin": "pill", "Erste Hilfe": "medical-bag", "Achtung": "alert-outline", "Strom": "flash",
    "Feuer": "fire", "Gift": "skull-crossbones-outline", "Steckdose": "power-socket-de", "Kabel": "cable-data",
    "USB": "usb", "Netzwerk": "lan", "WLAN": "wifi", "Akku": "battery-outline", "Glühbirne": "lightbulb-outline",
    "Werkzeug": "tools", "Schraube": "screw-flat-top", "Farbe": "format-paint", "Garten": "flower-outline",
    "Pflanze": "sprout-outline", "Kiste": "package-variant-closed", "Umzug": "truck-outline",
    "Ordner": "folder-outline", "Dokument": "file-document-outline", "Buch": "book-open-variant",
    "Stift": "pencil-outline", "Schlüssel": "key-variant", "Haus": "home-outline", "Keller": "stairs-down",
    "Kleidung": "tshirt-crew-outline", "Schuhe": "shoe-sneaker", "Bad": "shower-head", "Kosmetik": "lipstick",
    "Spielzeug": "teddy-bear", "Baby": "baby-face-outline", "Hund": "dog", "Katze": "cat", "Ball": "soccer",
    "Geschenk": "gift-outline", "Weihnachten": "pine-tree", "Stern": "star-outline", "Herz": "heart",
    "Smiley": "emoticon-happy-outline", "Pfeil hoch": "arrow-up-bold", "Pfeil runter": "arrow-down-bold",
    "Pfeil links": "arrow-left-bold", "Pfeil rechts": "arrow-right-bold", "Zerbrechlich": "glass-fragile",
    "Recycling": "recycle", "Uhr": "clock-outline", "Kalender": "calendar-month-outline",
}
_mdi = None


def _mdi_karte():
    global _mdi
    if _mdi is None:
        pfad = _finde("mdi.json")
        _mdi = json.load(open(pfad, encoding="utf-8")) if pfad else {}
    return _mdi


def symbol_name(name):
    """Deutscher Name aus SYMBOLE oder MDI-Name (mit/ohne "mdi:") -> MDI-Name; Fehler, wenn unbekannt."""
    n = name.strip()
    n = next((v for k, v in SYMBOLE.items() if k.lower() == n.lower()), n)
    n = n.lower().removeprefix("mdi:").strip().replace(" ", "-")
    if n not in _mdi_karte():
        raise ValueError(f"Unbekanntes Symbol „{name}“ – deutscher Name ({', '.join(list(SYMBOLE)[:6])} …) "
                         "oder Name aus materialdesignicons.com")
    return n


def symbol_bild(name, hoehe):
    """Symbol als Bild (Modus 1, Symbol = 1), etwa hoehe Punkte hoch."""
    pfad = _finde("materialdesignicons-webfont.ttf")
    if not pfad:
        raise ValueError("Symbolschrift materialdesignicons-webfont.ttf fehlt (in schriften/ legen)")
    zeichen = chr(_mdi_karte()[name])
    groesse = int(hoehe * 1.2)
    for _ in range(3):
        f = ImageFont.truetype(pfad, groesse)
        b = ImageDraw.Draw(Image.new("1", (1, 1))).textbbox((0, 0), zeichen, font=f)
        h = max(1, b[3] - b[1])
        if abs(h - hoehe) <= 1:
            break
        groesse = max(8, round(groesse * hoehe / h))
    t = Image.new("L", (max(1, b[2] - b[0]), max(1, b[3] - b[1])), 0)
    ImageDraw.Draw(t).text((-b[0], -b[1]), zeichen, font=f, fill=255)
    return t.point(lambda v: 255 if v >= 128 else 0).convert("1")


# ---------- Datum und fortlaufende Nummer ----------
def datum_text(vorsatz="", tage=0):
    import datetime
    d = datetime.date.today() + datetime.timedelta(days=int(tage or 0))
    return f"{(vorsatz or '').strip()} {d:%d.%m.%y}".strip()


def mit_datum(zeilen, vorsatz="", tage=0):
    """Datumszeile anhängen (bei schon 3 Zeilen an die letzte Zeile)."""
    dz = datum_text(vorsatz, tage)
    if not zeilen:
        return [dz]
    if len(zeilen) >= 3:
        return zeilen[:-1] + [f"{zeilen[-1]} · {dz}"]
    return zeilen + [dz]


def nummern(spanne):
    """"1-8" / "01-20" / "5" -> Liste der Nummern als Text (führende Nullen bleiben); höchstens 50."""
    spanne = (spanne or "").replace("–", "-").replace(" ", "")
    if not spanne:
        return []
    a, _, b = spanne.partition("-")
    if not a.isdigit() or (b and not b.isdigit()):
        raise ValueError(f"Nummer „{spanne}“ – Form 1-8 oder 01-20")
    von, bis = int(a), int(b or a)
    if bis < von or bis - von >= 50:
        raise ValueError("Nummern: höchstens 50 Etiketten, Ende ≥ Anfang")
    breite = len(a) if a.startswith("0") else 0
    return [str(n).zfill(breite) for n in range(von, bis + 1)]


def etiketten(zeilen, nummer="", datum=None, tage=0):
    """Liste der Etiketten (je eine Zeilenliste): Nummer statt "#" (sonst hinten an der letzten Zeile),
    Datum mit Vorsatz, wenn datum nicht None ist."""
    nrn = nummern(nummer)
    aus = []
    for n in (nrn or [None]):
        z = list(zeilen)
        if n is not None:
            if any("#" in x for x in z):
                z = [x.replace("#", n) for x in z]
            elif z:
                z[-1] = f"{z[-1]} {n}"
            else:
                z = [n]
        if datum is not None:
            z = mit_datum(z, datum, tage)
        aus.append(z)
    return aus


def _text_bild(zeilen, platz_b, platz_h, st=None):
    """Größter Textblock (Bild Modus 1, Text = 1), der in platz_b × platz_h passt (platz_b None = egal)."""
    st = stil(st)
    if st.gross:
        zeilen = [z.upper() for z in zeilen]
    pfad, kontur, schraeg, faktor = st.schnitt()
    neigung = 0.21 if schraeg else 0.0
    d = ImageDraw.Draw(Image.new("1", (1, 1)))
    groesse = platz_h // len(zeilen) + 4
    while True:
        f = ImageFont.truetype(pfad, groesse)
        sw = max(1, round(groesse / 22)) if kontur else 0
        boxen = [d.textbbox((0, 0), z, font=f, stroke_width=sw) for z in zeilen]
        hoehe = sum(b[3] - b[1] for b in boxen) + 4 * (len(zeilen) - 1)
        breite = max(round((b[2] - b[0]) * faktor + neigung * (b[3] - b[1])) for b in boxen)
        if groesse <= 8 or (hoehe <= platz_h and (platz_b is None or breite <= platz_b)):
            break
        groesse -= 1
    teile = []
    for z, b in zip(zeilen, boxen):
        w, h = max(1, b[2] - b[0]), max(1, b[3] - b[1])
        t = Image.new("L", (w, h), 0)
        ImageDraw.Draw(t).text((-b[0], -b[1]), z, font=f, fill=255, stroke_width=sw, stroke_fill=255)
        if faktor != 1.0:
            t = t.resize((max(1, round(w * faktor)), h), Image.LANCZOS)
        if neigung:
            zus = round(neigung * h)
            t = t.transform((t.width + zus, h), Image.AFFINE, (1, neigung, -zus, 0, 1, 0), Image.BICUBIC)
        teile.append(t.point(lambda v: 255 if v >= 128 else 0).convert("1"))
    block = Image.new("1", (max(t.width for t in teile), hoehe), 0)
    y = 0
    for t in teile:
        block.paste(1, ((block.width - t.width) // 2, y, (block.width - t.width) // 2 + t.width, y + t.height), t)
        y += t.height + 4
    return block


def _effekte(img, st, flaeche):
    """Rahmen, Negativ (nur innerhalb der Druckfläche) und Spiegelung."""
    if st is None:
        return img
    x0, y0, x1, y1 = flaeche
    if st.rahmen:
        ImageDraw.Draw(img).rectangle([x0 + 2, y0 + 1, x1 - 3, y1 - 2], outline=1, width=2)
    if st.negativ:
        teil = img.crop(flaeche).convert("L").point(lambda v: 0 if v else 255).convert("1")
        img.paste(teil, (x0, y0))
    if st.spiegel:
        img = img.transpose(Image.FLIP_LEFT_RIGHT)
    return img


def schrift_pfad(name=None):
    """Alt: Pfad der Schrift ohne Optionen."""
    return Stil(name).schnitt()[0]


def bild_laenge(laenge_mm, modell):
    """Bildlänge fürs Etikett: ohne Vorlauf und rechten Rand des Modells."""
    m = MODELLE[modell]
    return max(5, laenge_mm - m.get("vorlauf_mm", 0) - m.get("rand_rechts_mm", 0))


def _qr_bild(qr):
    m, s = qr_matrix(qr)
    img = Image.new("1", (len(m) * s, len(m) * s), 0)
    d = ImageDraw.Draw(img)
    for y, zeile in enumerate(m):
        for x, v in enumerate(zeile):
            if v:
                d.rectangle([x * s, y * s, x * s + s - 1, y * s + s - 1], fill=1)
    return img


def _links(qr, st, hoehe):
    """Bilder links vom Text: QR-Code, Symbol."""
    teile = [_qr_bild(qr)] if qr else []
    if st.symbol:
        teile.append(symbol_bild(st.symbol, hoehe))
    return teile


def passende_laenge(zeilen, qr=None, schrift=None):
    """Etikettlänge in mm, bei der Text (volle Höhe), QR-Code und Symbol passen, mit 2 mm Rand je Seite."""
    st = stil(schrift)
    platz_h = INHALT_HOEHE - (12 if st.rahmen else 6)
    teile = _links(qr, st, platz_h)
    breite = sum(t.width for t in teile) + RAND * max(0, len(teile) - (0 if zeilen else 1))
    if zeilen:
        breite += _text_bild(zeilen, None, platz_h, st).width
    breite += 2 * DPMM if st.rahmen else 0
    return max(15 if teile and not zeilen else 20, min(100, -(-(breite + 2 * RAND) // DPMM) + 1))


def bild_aus_text(zeilen, laenge_mm, test=False, qr=None, schrift=None):
    """Querformat-Bild: Breite = Bandlänge, Höhe = Druckkopf (96 Punkte).
    Links QR-Code und/oder Symbol, rechts daneben der Text (ohne Text: alles mittig)."""
    st = stil(schrift)
    L = laenge_mm * DPMM
    img = Image.new("1", (L, KOPF), 0)
    d = ImageDraw.Draw(img)
    oben = (KOPF - INHALT_HOEHE) // 2
    flaeche = (0, oben, L, oben + INHALT_HOEHE)
    if test:
        d.rectangle([0, oben, L - 1, oben + INHALT_HOEHE - 1], outline=1, width=2)
        d.line([0, oben, L - 1, oben + INHALT_HOEHE - 1], fill=1, width=2)
    platz_h = INHALT_HOEHE - (12 if st.rahmen else 6)
    rand = RAND + (DPMM if st.rahmen else 0)
    teile = _links(qr, st, platz_h)
    if not zeilen:
        x = (L - sum(t.width for t in teile) - RAND * (len(teile) - 1)) // 2
    else:
        x = rand
    for t in teile:
        y = (KOPF - t.height) // 2
        img.paste(1, (x, y, x + t.width, y + t.height), t)
        x += t.width + RAND
    if zeilen:
        platz_b = L - x - rand
        t = _text_bild(zeilen, platz_b, platz_h, st)
        tx = x + (platz_b - t.width) // 2
        ty = (KOPF - t.height) // 2
        img.paste(1, (tx, ty, tx + t.width, ty + t.height), t)
    return _effekte(img, st, flaeche)


# ---------- Druckerliste (drucker.json neben dem Programm) ----------
BANDFARBEN = {"weiß": (255, 255, 255), "gelb": (250, 214, 40), "blau": (90, 160, 225),
              "grün": (110, 200, 110), "transparent": (215, 222, 228), "rot": (225, 60, 60)}


def drucker_liste():
    pfad = os.environ.get("ETIKETT_DRUCKER") or os.path.join(_HIER, "drucker.json")
    try:
        with open(pfad, encoding="utf-8") as f:
            liste = json.load(f)
    except FileNotFoundError:
        return []
    try:
        with open(_band_pfad(), encoding="utf-8") as f:
            band = json.load(f)
    except (FileNotFoundError, ValueError):
        band = {}
    for d in liste:
        d["band"] = band.get(d["name"], d.get("band", "weiß"))
    return liste


def _band_pfad():
    return os.environ.get("ETIKETT_BAND") or os.path.join(_HIER, "band.json")


def band_setzen(name, farbe):
    """Eingelegte Bandfarbe eines Druckers merken (überschreibt drucker.json)."""
    try:
        with open(_band_pfad(), encoding="utf-8") as f:
            z = json.load(f)
    except (FileNotFoundError, ValueError):
        z = {}
    z[name] = farbe.strip().lower()
    with open(_band_pfad(), "w", encoding="utf-8") as f:
        json.dump(z, f, ensure_ascii=False, indent=1)


def drucker_waehlen(wahl=None):
    """Drucker nach Name oder Bandfarbe („gelb“) aus der Liste; ohne Angabe der erste."""
    liste = drucker_liste()
    if not wahl:
        return liste[0] if liste else None
    w = wahl.strip().lower()
    for feld in ("name", "band", "bt", "adresse", "modell"):
        for d in liste:
            if str(d.get(feld, "")).lower() == w:
                return d
    woerter = w.split()
    for d in liste:                                  # „E16 schwarz“ -> „E16 eckig schwarz“
        if all(x in d["name"].lower().split() for x in woerter):
            return d
    for d in liste:                                  # „gelbes Band“ …
        if d.get("band") and d["band"].lower() in w:
            return d
    raise ValueError(f"Kein Drucker „{wahl}“ – vorhanden: " +
                     ", ".join(f"{d['name']} ({d.get('band', '?')}es Band)" for d in liste))


def vorschau_bild(img, band="weiß"):
    """Druckbild (1 = schwarz) als Vorschau auf der Bandfarbe."""
    farbe = BANDFARBEN.get((band or "weiß").lower(), BANDFARBEN["weiß"])
    hinter = Image.new("RGB", img.size, farbe)
    hinter.paste((20, 20, 20), mask=img.convert("L"))
    return hinter


def spalten_aus_bild(img):
    """Spaltenweise packen (Spalte = Position entlang des Bandes),
    Bit (y & 7) in Byte y >> 3 (wie ImgConverter.GetBytes)."""
    w, h = img.size
    px = img.load()
    out = []
    for x in range(w):
        sp = bytearray(h // 8)
        for y in range(h):
            if px[x, y]:
                sp[y >> 3] |= 1 << (y & 7)
        out.append(bytes(sp))
    return out


def main():
    ap = argparse.ArgumentParser(description="Etiketten auf Katasymbol E16/E10/T50M Pro drucken")
    ap.add_argument("zeilen", nargs="*", help="Text, jede Angabe eine Zeile")
    ap.add_argument("--text", help='Text in einem Stück, Zeilen getrennt durch "|" (für Home Assistant)')
    ap.add_argument("--qr", help="Inhalt für einen QR-Code (Link, Text …), links neben dem Text")
    ap.add_argument("--status", action="store_true", help="Drucker und Rolle abfragen")
    ap.add_argument("--json", action="store_true", help="mit --status: nur Status als JSON (für Home Assistant)")
    ap.add_argument("--vorschau", action="store_true", help="nur vorschau.png speichern")
    ap.add_argument("--ausgabe", help="Pfad für die Vorschau (Standard: vorschau.png neben dem Programm)")
    ap.add_argument("--test", action="store_true", help="Rahmen + Diagonale mitdrucken")
    ap.add_argument("--laenge", type=int, default=0, help="Etikettlänge mm (0 = aus Rolle, -1 = passend zum Text)")
    ap.add_argument("--zeilen", dest="anzahl", type=int, default=0, choices=range(0, 4), help="Zeilenzahl erzwingen (0 = wie angegeben)")
    ap.add_argument("--dichte", type=int, default=4, choices=range(1, 8), help="1–7")
    ap.add_argument("--drucker", help="Drucker aus drucker.json: Name oder Bandfarbe (z. B. gelb)")
    ap.add_argument("--liste", action="store_true", help="Drucker aus drucker.json als JSON ausgeben")
    ap.add_argument("--schrift", help="Schrift: " + ", ".join(FAMILIEN))
    ap.add_argument("--stil", default="Fett", help="Häkchen, mit Komma getrennt: " + ", ".join(STILE))
    ap.add_argument("--schriften", action="store_true", help="vorhandene Schriften als JSON ausgeben")
    ap.add_argument("--symbol", default="", help="Symbol vor dem Text: deutscher Name (z. B. Schneeflocke) oder MDI-Name")
    ap.add_argument("--datum", metavar="VORSATZ", help='Datum dazudrucken, mit Vorsatz (z. B. "Eingefroren"; "" = nur Datum)')
    ap.add_argument("--tage", type=int, default=0, help="Tage zum heutigen Datum dazuzählen (z. B. 90 für Haltbar bis)")
    ap.add_argument("--nummer", default="", help='fortlaufende Nummer, z. B. 1-8 oder 01-20; "#" im Text = Stelle der Nummer')
    ap.add_argument("--band", metavar="FARBE", help="mit --drucker: eingelegte Bandfarbe merken (weiß, gelb, blau …)")
    ap.add_argument("--modell", choices=sorted(MODELLE), help="Druckermodell (sonst aus drucker.json bzw. E16)")
    ap.add_argument("--adresse", help="Bluetooth-Adresse des Druckers (sonst drucker.json / ETIKETT_ADRESSE)")
    ap.add_argument("--abschaltzeit", type=int, metavar="SEKUNDEN", help="automatische Abschaltung setzen (Werk: 600)")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args()
    if SCHRIFT is None:
        sys.exit("Schrift DejaVuSans-Bold.ttf nicht gefunden – neben das Programm legen oder ETIKETT_SCHRIFT setzen.")
    if a.band:
        d = drucker_waehlen(a.drucker)
        band_setzen(d["name"], a.band)
        print(f"{d['name']}: {a.band}es Band")
        return
    if a.schriften:
        print(json.dumps(schriften(), ensure_ascii=False))
        return
    sp = stil(a.schrift or None, a.stil, a.symbol or None)
    if a.liste:
        print(json.dumps(drucker_liste(), ensure_ascii=False))
        return
    d = drucker_waehlen(a.drucker) if (a.drucker or not a.adresse) else None
    a.adresse = a.adresse or (d or {}).get("adresse") or ADRESSE
    a.modell = a.modell or (d or {}).get("modell") or "E16"
    band = (d or {}).get("band", "weiß")
    if a.modell not in MODELLE:
        sys.exit(f"Modell {a.modell} wird (noch) nicht unterstützt")
    global DEBUG
    DEBUG = a.debug
    if a.text:
        a.zeilen += [z.strip() for z in a.text.replace("\\n", "|").split("|") if z.strip()]
    a.zeilen = zeilen_verteilen(a.zeilen, a.anzahl)
    if len(a.zeilen) > 3:
        sys.exit("Höchstens 3 Zeilen passen auf das Band.")
    datum = None if a.datum is None or a.datum == "-" else a.datum
    alle = etiketten(a.zeilen, a.nummer, datum, a.tage) if (a.nummer or datum is not None) else [a.zeilen]
    längste = max(alle, key=lambda z: passende_laenge(z, a.qr, sp) if z else 0)

    if a.vorschau:
        z = alle[0] or ([] if (a.qr or sp.symbol) else ["TEST"])
        if a.modell == "T50":
            laenge = a.laenge if a.laenge > 0 else 80
        else:
            laenge = passende_laenge(längste or z, a.qr, sp) if a.laenge < 0 else (a.laenge or 40)
        _, img = druckbild(a.modell, z, laenge, a.test, a.qr, schrift=sp)
        ziel = a.ausgabe or os.path.join(os.path.dirname(os.path.realpath(__file__)), "vorschau.png")
        vorschau_bild(img, band).save(ziel)
        print(f"{laenge} mm")
        return

    p = Drucker(a.adresse, modell=a.modell)
    try:
        if a.abschaltzeit is not None:
            print("Abschaltzeit:", p.abschaltzeit(a.abschaltzeit), "s")
            return
        if a.status or not (alle[0] or a.qr or sp.symbol):
            st = p.status()
            if a.json:
                print(json.dumps(st or {}))
                return
            print("Status:", st)
            print("Rolle:", p.material())
            print("Abschaltzeit:", p.abschaltzeit(), "s")
            return
        m = p.material() or {}
        if a.modell == "T50":                       # Etiketten mit fester Größe
            laenge = a.laenge if a.laenge > 0 else (m.get("laenge_mm") or 80)
        else:
            laenge = passende_laenge(längste, a.qr, sp) if a.laenge < 0 else (a.laenge or m.get("laenge_mm") or 40)
        for i, z in enumerate(alle):
            img, _ = druckbild(a.modell, z, laenge, a.test, a.qr, m, sp)
            p.drucken(druckspalten(a.modell, img), a.dichte)
            if len(alle) > 1:
                print(f"{i + 1}/{len(alle)} gedruckt", flush=True)
        print("gedruckt")
        try:
            print("STATUS " + json.dumps(p.status() or {}))
        except Exception:
            pass
    finally:
        p.close()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, ConnectionError, RuntimeError) as e:
        sys.exit(f"Fehler: {e}")
