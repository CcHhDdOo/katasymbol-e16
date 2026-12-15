#!/usr/bin/env python3
"""Druckseite fürs Handy: das Handy verbindet sich per Bluetooth (Chrome, Web Serial)
mit dem Drucker und reicht die Bytes nur weiter. Der Druckablauf selbst läuft hier
auf dem Server (etikett.py), über eine WebSocket-Verbindung durchs Handy.

Erreichbar über Tailscale-HTTPS (Chrome erlaubt Bluetooth nur auf HTTPS-Seiten).
"""
import asyncio, base64, io, json, os, queue, sys, threading, time
from aiohttp import web, WSMsgType

HIER = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HIER)
import etikett as E

PORT = int(os.environ.get("ETIKETT_HANDY_PORT", "8197"))
E.DEBUG = os.environ.get("ETIKETT_DEBUG") == "1"     # Protokoll-Mitschnitt ins Journal
MODELLE = sorted(E.MODELLE)


class HandyVerbindung:
    """Verbindung zum Drucker über das Handy (Gegenstück zu etikett.BtVerbindung)."""
    NACHLESEN = 0.25          # Antwort kann über das Netz in Stücken ankommen

    def __init__(self, loop, ws):
        self.loop, self.ws = loop, ws
        self.ein = queue.Queue()
        self.offen = True

    def close(self):
        self.offen = False

    def _schicken(self, nachricht):
        if not self.offen:
            raise ConnectionError("Verbindung zum Handy getrennt")
        asyncio.run_coroutine_threadsafe(self.ws.send_json(nachricht), self.loop).result(10)

    def senden(self, daten, pause=0.0):
        self._schicken({"typ": "w", "d": base64.b64encode(daten).decode(), "p": int(pause * 1000)})

    def leeren(self):
        while True:
            try:
                self.ein.get_nowait()
            except queue.Empty:
                return

    @staticmethod
    def _vollstaendig(d):
        return len(d) >= 4 and d[0] == 0x7E and d[1] == 0x5A and len(d) >= (d[2] | d[3] << 8) + 4

    def lesen(self, warte=4.0):
        try:
            d = bytearray(self.ein.get(timeout=warte + 1.0))   # +1 s fürs Netz
        except queue.Empty:
            return b""
        ende = time.monotonic() + self.NACHLESEN
        # Antwortrahmen 7E 5A, Länge (LE) + 4 Bytes: vollständig -> sofort zurück.
        # Jede gesparte Wartezeit zählt: der E10 bricht ab, wenn die Daten nach
        # dem Druckstart zu lange ausbleiben.
        while not self._vollstaendig(d) and (rest := ende - time.monotonic()) > 0:
            try:
                d += self.ein.get(timeout=rest)
            except queue.Empty:
                break
        return bytes(d)


def _zeilen(text, anzahl):
    z = [t.strip() for t in (text or "").replace("//", "\n").split("\n") if t.strip()]
    z = E.zeilen_verteilen(z, anzahl)
    if len(z) > 3:
        raise ValueError("Höchstens 3 Zeilen passen aufs Band.")
    return z


def _laenge(z, qr, laenge, rolle=None, modell="E16", schrift=None):
    if modell == "T50":                        # feste Etikettgröße
        return laenge if laenge > 0 else ((rolle or {}).get("laenge_mm") or 80)
    if laenge < 0:
        return E.passende_laenge(z, qr, schrift)
    return laenge or (rolle or {}).get("laenge_mm") or 40


async def drucker(_):
    """Bekannte Drucker (ohne Adressen – die braucht das Handy nicht)."""
    return web.json_response([{k: d.get(k, "") for k in ("name", "modell", "band", "gehaeuse")}
                              for d in E.drucker_liste() if d.get("modell") in E.MODELLE])


async def band(req):
    """Eingelegte Bandfarbe eines Druckers ändern (gilt auch für Home Assistant)."""
    d = await req.json()
    name, farbe = str(d.get("name", "")), str(d.get("band", "")).lower()
    if farbe not in E.BANDFARBEN or not any(x["name"] == name for x in E.drucker_liste()):
        return web.json_response({"fehler": "Unbekannter Drucker oder Farbe"}, status=400)
    E.band_setzen(name, farbe)
    return web.json_response({"ok": True})


async def schriften(_):
    return web.json_response(E.schriften())


async def stile(_):
    return web.json_response(E.STILE)


async def symbole(_):
    return web.json_response(list(E.SYMBOLE))


def _extras(q, z):
    """Zeilen aller Etiketten (Nummer, Datum) aus den Anfrage-Parametern."""
    datum = q.get("datum") if str(q.get("mit_datum", "")).lower() in ("1", "true", "on") else None
    if datum is None and not q.get("nummer"):
        return [z]
    return E.etiketten(z, q.get("nummer", ""), datum or "", int(q.get("tage") or 0))


async def farben(_):
    return web.json_response(list(E.BANDFARBEN))


async def modelle(_):
    return web.json_response(MODELLE)


async def seite(_):
    return web.FileResponse(os.path.join(HIER, "handy", "index.html"),
                            headers={"Cache-Control": "no-cache"})


async def datei(req):
    name = req.match_info["name"]
    pfad = os.path.join(HIER, "handy", name)
    if "/" in name or not os.path.isfile(pfad):
        raise web.HTTPNotFound()
    return web.FileResponse(pfad, headers={"Cache-Control": "no-cache"})


async def vorschau(req):
    q = req.query
    try:
        z = _zeilen(q.get("text", ""), int(q.get("zeilen", 0)))
        qr = q.get("qr") or None
        if not z and not qr:
            z = ["Vorschau"]
        modell = q.get("modell", "E16") if q.get("modell") in E.MODELLE else "E16"
        sp = E.stil(q.get("schrift") or None, q.get("stil", ""), q.get("symbol") or None)
        platzhalter = z == ["Vorschau"] and not q.get("text", "").strip()
        extra = sp.symbol or q.get("nummer") or str(q.get("mit_datum", "")).lower() in ("1", "true", "on")
        alle = _extras(q, [] if (platzhalter and extra) else z)
        z = alle[0]
        laenge = max(_laenge(x, qr, int(q.get("laenge", -1)), None, modell, sp) for x in alle)
        _, img = E.druckbild(modell, z, laenge, False, qr, schrift=sp)
    except Exception as e:
        return web.json_response({"fehler": str(e)}, status=400)
    b = io.BytesIO()
    E.vorschau_bild(img, q.get("band", "weiß")).save(b, "PNG")
    return web.Response(body=b.getvalue(), content_type="image/png",
                        headers={"X-Laenge-mm": str(laenge), "X-Anzahl": str(len(alle)), "Cache-Control": "no-store"})


def _auftrag(verb, auftrag, melden):
    """Läuft in einem eigenen Thread (etikett.py arbeitet blockierend)."""
    p = E.Drucker(verbindung=verb, modell=auftrag.get("modell", "E16"))
    if auftrag["typ"] == "status":
        return {"status": p.status(), "rolle": p.material()}
    z = _zeilen(auftrag.get("text", ""), int(auftrag.get("zeilen", 0)))
    qr = auftrag.get("qr") or None
    sp = E.stil(auftrag.get("schrift") or None, auftrag.get("stil", ""), auftrag.get("symbol") or None)
    alle = _extras(auftrag, z)
    if not alle[0] and not qr and not sp.symbol:
        raise ValueError("Kein Text und kein QR-Inhalt.")
    melden("Rolle abfragen …")
    rolle = p.material() or {}
    laenge = max(_laenge(x, qr, int(auftrag.get("laenge", -1)), rolle, p.modell, sp) for x in alle)
    for i, zz in enumerate(alle):
        img, _ = E.druckbild(p.modell, zz, laenge, False, qr, rolle, sp)
        melden(f"Druckt {laenge} mm …" if len(alle) == 1 else f"Druckt {i + 1} von {len(alle)} ({laenge} mm) …")
        p.drucken(E.druckspalten(p.modell, img), int(auftrag.get("dichte", 4)))
    return {"gedruckt": True, "laenge_mm": laenge, "anzahl": len(alle), "status": p.status()}


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    loop = asyncio.get_running_loop()
    verb = None
    arbeit = None

    async def ausfuehren(auftrag):
        nonlocal verb
        verb = HandyVerbindung(loop, ws)
        def melden(t):
            asyncio.run_coroutine_threadsafe(ws.send_json({"typ": "meldung", "text": t}), loop)
        try:
            erg = await asyncio.to_thread(_auftrag, verb, auftrag, melden)
            await ws.send_json({"typ": "fertig", "auftrag": auftrag["typ"], **erg})
        except Exception as e:
            if not ws.closed:
                await ws.send_json({"typ": "fehler", "text": str(e)})
        finally:
            verb.close()

    async for m in ws:
        if m.type != WSMsgType.TEXT:
            continue
        n = json.loads(m.data)
        if n.get("typ") == "r":
            if verb:
                verb.ein.put(base64.b64decode(n["d"]))
        elif n.get("typ") in ("druck", "status"):
            if arbeit and not arbeit.done():
                await ws.send_json({"typ": "fehler", "text": "Es läuft schon ein Auftrag."})
                continue
            arbeit = asyncio.create_task(ausfuehren(n))
    if verb:
        verb.close()
    return ws


def main():
    app = web.Application()
    app.router.add_get("/", seite)
    app.router.add_get("/vorschau", vorschau)
    app.router.add_get("/modelle", modelle)
    app.router.add_get("/drucker", drucker)
    app.router.add_get("/farben", farben)
    app.router.add_get("/schriften", schriften)
    app.router.add_get("/stile", stile)
    app.router.add_get("/symbole", symbole)
    app.router.add_post("/band", band)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/{name}", datei)
    web.run_app(app, host="127.0.0.1", port=PORT, print=None)


if __name__ == "__main__":
    main()
