#!/usr/bin/env python3
"""Print labels on the Katasymbol / SUPVAN E16 label printer from Linux
(Bluetooth Classic, RFCOMM channel 1, no pairing needed).

Etiketten auf dem Katasymbol/SUPVAN E16 drucken.

The print protocol was re-implemented independently by studying how the
official Android app talks to the printer (interoperability). No code from
the app is included. Frame format/commands as also described in heeen/supvan-cups
(which targets the T50 series; the E16 needs a different print flow, see README).

  etikett.py --adresse AA:BB:CC:DD:EE:FF --status
  etikett.py "Keller" --vorschau             nur Vorschau-PNG, nicht drucken
  etikett.py "Keller" "Weihnachten"          drucken (jede Angabe = eine Zeile)

Die Adresse kann statt --adresse auch in der Umgebungsvariable ETIKETT_ADRESSE stehen.
"""
import argparse, ctypes, json, os, socket, struct, sys, time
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

# Befehle
CHECK_DEVICE, INQUIRY_STA, START_PRINT, STOP_PRINT = 0x12, 0x11, 0x13, 0x14
READ_POWER_OFF, SET_POWER_OFF = 0x41, 0x42
BUF_FULL, NEXT_ZIPPEDBULK, PAPER_BACK, DENSITY, RETURN_MAT = 0x10, 0x5C, 0xBA, 0xC9, 0x30


def akku_aus_antwort(r):
    """Akku aus der Statusantwort: Bytes 24/25 = Spannung in mV (wie die App).
    Prozent grob nach der Stufen-Einteilung der App (3,7/3,8/3,9/3,95 V)."""
    if len(r) < 26:
        return {}
    v = (r[24] | r[25] << 8) / 1000
    punkte = [(3.6, 0), (3.7, 10), (3.8, 35), (3.9, 60), (3.95, 75), (4.1, 100)]
    if v <= punkte[0][0]:
        pr = 0
    elif v >= punkte[-1][0]:
        pr = 100
    else:
        for (v1, p1), (v2, p2) in zip(punkte, punkte[1:]):
            if v1 <= v <= v2:
                pr = round(p1 + (p2 - p1) * (v - v1) / (v2 - v1))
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


class Drucker:
    def __init__(self, adresse=None):
        adresse = adresse or ADRESSE
        if not adresse:
            raise ValueError("Bluetooth-Adresse fehlt: --adresse AA:BB:CC:DD:EE:FF oder ETIKETT_ADRESSE setzen")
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

    # ---- Transport ----
    def _leeren(self):
        self.s.setblocking(False)
        try:
            while self.s.recv(1024):
                pass
        except (BlockingIOError, socket.timeout, OSError):
            pass

    def _lesen(self, warte=4.0):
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

    def befehl(self, c, a=0, b=None):
        for _ in range(2):
            self._leeren()
            self.s.sendall(_cmd(c, a, b))
            r = self._lesen()
            if c != INQUIRY_STA:
                _log(f"TX {c:02x} {a} {b if b is not None else ''} -> RX {r[:24].hex()}")
            if r or c not in (INQUIRY_STA, CHECK_DEVICE, RETURN_MAT):
                return r
        return r

    # ---- Abfragen ----
    def status(self):
        r = self.befehl(INQUIRY_STA)
        if len(r) < 20 or r[7] != INQUIRY_STA:
            return None
        b0, b1, b2, b3 = r[14:18]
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
        """spalten: je BPL Bytes, eine pro 1/8 mm Bandlänge."""
        puffer, zurueck = _puffer(spalten, dichte)
        bloecke = [_lzma(p) for p in puffer]
        _log(f"{len(spalten)} Spalten -> {len(puffer)} Puffer, komprimiert {[len(b) for b in bloecke]}, zurück {zurueck}")

        self.s.sendall(_cmd(DENSITY, int((((dichte - 1) / 10) + 0.8) * 100)))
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
            for j in range(4):
                if j:
                    time.sleep(0.05)
                self.s.sendall(rahmen[j * 128:(j + 1) * 128])
            r = self._lesen()
            _log(f"  Paket {i + 1}/{n} -> {r[:20].hex()}")
            if not r:
                raise RuntimeError(f"Datenpaket {i + 1} nicht bestätigt")
        time.sleep(0.05)
        if not self.befehl(BUF_FULL, 0):
            raise RuntimeError("BUF_FULL ohne Antwort")


# ---------- Puffer (T16Print.initLZMAData) ----------
def _puffer(spalten, dichte):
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
        b0 |= (1 & 7) << 4                      # Cut = 1: nach dem Etikett schneiden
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


def _schrift_fuer(d, zeilen, platz_b, platz_h):
    """Größte Schrift, mit der die Zeilen in platz_b × platz_h passen (platz_b None = egal)."""
    groesse = platz_h // len(zeilen) + 4
    while True:
        f = ImageFont.truetype(SCHRIFT, groesse)
        boxen = [d.textbbox((0, 0), z, font=f) for z in zeilen]
        hoehe = sum(b[3] - b[1] for b in boxen) + 4 * (len(zeilen) - 1)
        if groesse <= 8 or (hoehe <= platz_h and (platz_b is None or max(b[2] - b[0] for b in boxen) <= platz_b)):
            return f, boxen, hoehe
        groesse -= 1


def passende_laenge(zeilen, qr=None):
    """Etikettlänge in mm, bei der Text (volle Höhe) und ggf. QR-Code passen, mit 2 mm Rand je Seite."""
    breite = 0
    if qr:
        m, s = qr_matrix(qr)
        breite += len(m) * s
    if zeilen:
        d = ImageDraw.Draw(Image.new("1", (1, 1)))
        _, boxen, _ = _schrift_fuer(d, zeilen, None, INHALT_HOEHE - 6)
        breite += max(b[2] - b[0] for b in boxen) + (RAND if qr else 0)
    return max(15 if qr and not zeilen else 20, min(100, -(-(breite + 2 * RAND) // DPMM) + 1))


def bild_aus_text(zeilen, laenge_mm, test=False, qr=None):
    """Querformat-Bild: Breite = Bandlänge, Höhe = Druckkopf (96 Punkte).
    Mit qr: QR-Code links, Text rechts daneben (ohne Text: QR mittig)."""
    L = laenge_mm * DPMM
    img = Image.new("1", (L, KOPF), 0)
    d = ImageDraw.Draw(img)
    oben = (KOPF - INHALT_HOEHE) // 2
    if test:
        d.rectangle([0, oben, L - 1, oben + INHALT_HOEHE - 1], outline=1, width=2)
        d.line([0, oben, L - 1, oben + INHALT_HOEHE - 1], fill=1, width=2)
    x0 = 0
    if qr:
        m, s = qr_matrix(qr)
        g = len(m) * s
        qx = RAND if zeilen else (L - g) // 2
        qy = (KOPF - g) // 2
        for y, zeile in enumerate(m):
            for x, v in enumerate(zeile):
                if v:
                    d.rectangle([qx + x * s, qy + y * s, qx + x * s + s - 1, qy + y * s + s - 1], fill=1)
        x0 = qx + g
        if not zeilen:
            return img
    platz_b = L - x0 - 2 * RAND if qr else L - 4 * DPMM
    f, boxen, hoehe = _schrift_fuer(d, zeilen, platz_b, INHALT_HOEHE - 6)
    y = (KOPF - hoehe) // 2
    for z, b in zip(zeilen, boxen):
        if qr:
            x = x0 + RAND + (platz_b - (b[2] - b[0])) // 2 - b[0]
        else:
            x = (L - (b[2] - b[0])) // 2 - b[0]
        d.text((x, y - b[1]), z, font=f, fill=1)
        y += b[3] - b[1] + 4
    return img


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
    ap = argparse.ArgumentParser(description="Etiketten auf dem Katasymbol E16 drucken")
    ap.add_argument("zeilen", nargs="*", help="Text, jede Angabe eine Zeile")
    ap.add_argument("--text", help='Text in einem Stück, Zeilen getrennt durch "|" (für Home Assistant)')
    ap.add_argument("--qr", help="Inhalt für einen QR-Code (Link, Text …), links neben dem Text")
    ap.add_argument("--adresse", help="Bluetooth-Adresse des Druckers (sonst ETIKETT_ADRESSE)")
    ap.add_argument("--status", action="store_true", help="Drucker und Rolle abfragen")
    ap.add_argument("--abschaltzeit", type=int, metavar="SEKUNDEN", help="automatische Abschaltung setzen (Werk: 600)")
    ap.add_argument("--json", action="store_true", help="mit --status: nur Status als JSON (für Home Assistant)")
    ap.add_argument("--vorschau", action="store_true", help="nur vorschau.png speichern")
    ap.add_argument("--ausgabe", help="Pfad für die Vorschau (Standard: vorschau.png neben dem Programm)")
    ap.add_argument("--test", action="store_true", help="Rahmen + Diagonale mitdrucken")
    ap.add_argument("--laenge", type=int, default=0, help="Etikettlänge mm (0 = aus Rolle, -1 = passend zum Text)")
    ap.add_argument("--zeilen", dest="anzahl", type=int, default=0, choices=range(0, 4), help="Zeilenzahl erzwingen (0 = wie angegeben)")
    ap.add_argument("--dichte", type=int, default=4, choices=range(1, 8), help="1–7")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args()
    if SCHRIFT is None:
        sys.exit("Schrift DejaVuSans-Bold.ttf nicht gefunden – neben das Programm legen oder ETIKETT_SCHRIFT setzen.")
    global DEBUG
    DEBUG = a.debug
    if a.text:
        a.zeilen += [z.strip() for z in a.text.replace("\\n", "|").split("|") if z.strip()]
    a.zeilen = zeilen_verteilen(a.zeilen, a.anzahl)
    if len(a.zeilen) > 3:
        sys.exit("Höchstens 3 Zeilen passen auf das 12-mm-Band.")

    if a.vorschau:
        z = a.zeilen or ([] if a.qr else ["TEST"])
        laenge = passende_laenge(z, a.qr) if a.laenge < 0 else (a.laenge or 40)
        img = bild_aus_text(z, laenge, a.test, a.qr)
        ziel = a.ausgabe or os.path.join(os.path.dirname(os.path.realpath(__file__)), "vorschau.png")
        img.convert("L").point(lambda v: 255 - v).save(ziel)
        print(f"{laenge} mm")
        return

    p = Drucker(a.adresse)
    try:
        if a.abschaltzeit is not None:
            print("Abschaltzeit:", p.abschaltzeit(a.abschaltzeit), "s")
            return
        if a.status or not (a.zeilen or a.qr):
            st = p.status()
            if a.json:
                print(json.dumps(st or {}))
                return
            print("Status:", st)
            print("Rolle:", p.material())
            print("Abschaltzeit:", p.abschaltzeit(), "s")
            return
        m = p.material() or {}
        laenge = passende_laenge(a.zeilen, a.qr) if a.laenge < 0 else (a.laenge or m.get("laenge_mm") or 40)
        img = bild_aus_text(a.zeilen, laenge, a.test, a.qr)
        spalten = spalten_aus_bild(img) + [bytes(BPL)] * (NACHLAUF_MM * DPMM)
        p.drucken(spalten, a.dichte)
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
