# -*- coding: utf-8 -*-
"""
Cloud-Funktion „fritz“: fragt die Fritzbox über ihre MyFRITZ!-Adresse ab (TR-064 über https) und legt den Stand
unter app/d/fritz-box in der Datenbank ab. Aufgerufen wird sie nur von der App, es gibt keinen Zeitplan.

  {"do": "save", "url", "user", "password"}  Admin: Zugangsdaten prüfen und speichern
  {"do": "delete"}                           Admin: Zugangsdaten löschen
  {"do": "refresh"}                          bestätigte Benutzer: Stand erneuern (frühestens nach 8 Sekunden)

Wer Admin oder bestätigt ist, entscheiden allein die Regeln der Datenbank: Die Funktion liest mit dem Token des
Aufrufers. Die Zugangsdaten liegen unter „fritzcfg“. Dafür gibt es bewusst keine Regel, also kann sie kein Benutzer lesen.
"""

import base64
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import xml.etree.ElementTree as ET

import functions_framework

import fritz_monitor as fm

# Die Fritzbox schreibt ihr Protokoll in Ortszeit
os.environ["TZ"] = "Europe/Berlin"
time.tzset()
# Hier keine Verlaufsdateien schreiben, das Dateisystem liegt im Arbeitsspeicher
fm.HISTORY_CSV = fm.EVENTS_CSV = os.devnull

DB = "https://" + fm.FIREBASE_HOST
ORIGIN = "https://josontag-git.github.io"
META = ("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token?scopes="
        "https://www.googleapis.com/auth/firebase.database,https://www.googleapis.com/auth/userinfo.email")
MIN_AGE = 8
BAD_PAUSE = 900  # nach abgelehnter Anmeldung so lange nicht mehr anklopfen, sonst sperrt die Fritzbox
TLS = ssl.create_default_context()


# ---- Datenbank ---------------------------------------------------------------
_token = {"v": "", "end": 0}


def server_token():
    if time.time() > _token["end"]:
        req = urllib.request.Request(META, headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        _token.update(v=d["access_token"], end=time.time() + int(d["expires_in"]) - 120)
    return _token["v"]


def _open(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}, **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"null")


def db(path, method="GET", body=None):
    """Zugriff mit den Rechten der Funktion."""
    return _open("%s/%s.json" % (DB, path), method, body, {"Authorization": "Bearer " + server_token()})


def may_read(path, token):
    """Lässt die Datenbank den Aufrufer diesen Pfad lesen?"""
    try:
        _open("%s/%s.json?shallow=true&auth=%s" % (DB, path, urllib.parse.quote(token, safe="")))
        return True
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403):
            return False
        raise


def uid_of(token):
    """Benutzer-ID aus dem Token. Nur verwenden, nachdem may_read das Token bestätigt hat."""
    p = token.split(".")[1]
    d = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    return str(d.get("user_id") or d["sub"])


# ---- Fritzbox über das Internet ------------------------------------------------
class DigestOpener:
    """Ersatz für den urllib-Opener: eine stehende https-Verbindung, Anmeldung per Digest (oder Basic) und
    höchstens ein neuer Anmeldeversuch je Anfrage, damit die Fritzbox den Zugang nicht sperrt."""

    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.conn, self.chal, self.nc = None, None, 0

    def _auth(self, method, uri):
        c = self.chal
        if not c:
            return None
        if c["scheme"] == "basic":
            return "Basic " + base64.b64encode(("%s:%s" % (self.user, self.password)).encode("utf-8")).decode()
        algo = c.get("algorithm", "MD5")
        fn = hashlib.sha256 if algo.upper().startswith("SHA-256") else hashlib.md5
        h = lambda x: fn(x.encode("utf-8")).hexdigest()
        ha1, ha2 = h("%s:%s:%s" % (self.user, c.get("realm", ""), self.password)), h("%s:%s" % (method, uri))
        out = 'Digest username="%s", realm="%s", nonce="%s", uri="%s"' % (self.user.replace('"', ""), c.get("realm", ""), c.get("nonce", ""), uri)
        if "qop" in c:
            self.nc += 1
            nc, cn = "%08x" % self.nc, secrets.token_hex(8)
            out += ', qop=auth, nc=%s, cnonce="%s", response="%s"' % (nc, cn, h(":".join([ha1, c["nonce"], nc, cn, "auth", ha2])))
        else:
            out += ', response="%s"' % h(":".join([ha1, c["nonce"], ha2]))
        if "algorithm" in c:
            out += ", algorithm=" + algo
        if "opaque" in c:
            out += ', opaque="%s"' % c["opaque"]
        return out

    def _challenge(self, headers):
        best = None
        for line in headers.get_all("WWW-Authenticate") or []:
            scheme, _, rest = line.partition(" ")
            c = {k.lower(): a or b for k, a, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', rest)}
            c["scheme"] = scheme.lower()
            if c["scheme"] == "digest" and "nonce" in c:
                return c
            if c["scheme"] == "basic":
                best = c
        return best

    def _send(self, method, uri, data, headers):
        for again in (False, True):
            fresh = self.conn is None
            try:
                if fresh:
                    self.conn = http.client.HTTPSConnection(self.host, self.port, timeout=10, context=TLS)
                h = dict(headers)
                a = self._auth(method, uri)
                if a:
                    h["Authorization"] = a
                self.conn.request(method, uri, body=data, headers=h)
                r = self.conn.getresponse()
                return r, r.read()
            except (http.client.HTTPException, OSError) as e:
                self.close()
                # Nur eine stehende Verbindung kann die Box zwischendurch geschlossen haben
                if fresh or again or isinstance(e, socket.timeout):
                    raise urllib.error.URLError(e)

    def open(self, req, timeout=None):
        if isinstance(req, str):
            req = urllib.request.Request(req)
        uri, method = req.selector, req.get_method()
        headers = dict(req.header_items())
        r, body = self._send(method, uri, req.data, headers)
        if r.status == 401:
            had, new = self.chal, self._challenge(r.headers)
            # Mit abgelehnter Anmeldung nur dann noch einmal, wenn die Box das alte Einmalwort für abgelaufen erklärt
            if new and (had is None or str(new.get("stale", "")).lower() == "true"):
                self.chal, self.nc = new, 0
                r, body = self._send(method, uri, req.data, headers)
        if r.status >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status, r.reason, r.headers, io.BytesIO(body))
        return io.BytesIO(body)

    def close(self):
        if self.conn:
            self.conn.close()
        self.conn = None


class RemoteBox(fm.TR064):
    def __init__(self, host, port, user, password):
        super().__init__(host, user, password)
        self.root = "https://%s:%d" % (host, port)
        self.base = self.root + "/tr064"
        self.opener = DigestOpener(host, port, user, password)

    def discover(self):
        try:
            with self.opener.open(self.base + "/tr64desc.xml"):
                pass
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise fm.AuthError("Benutzername oder Kennwort falsch, oder dem Benutzer fehlt der Zugang aus dem Internet.")
        except urllib.error.URLError:
            pass  # meldet der eigentliche Abruf
        return super().discover()

    def fetch_path(self, path):
        path = re.sub(r"^https?://[^/]+", "", path)
        try:
            return super().fetch_path(self.base + path)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise
            return super().fetch_path(self.root + path)


def parse_url(text):
    """„abc.myfritz.net:47123“ oder vollständige Adresse -> (Name, Port)."""
    t = str(text or "").strip()
    m = re.match(r"^(?:https://)?([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)+)(?::(\d{1,5}))?(?:/.*)?$", t)
    if not m or re.match(r"^[\d.]+$", m.group(1)) or m.group(1).lower() in ("fritz.box", "metadata.google.internal") or not 0 < int(m.group(2) or 443) < 65536:
        raise ValueError("Bitte die Internetadresse der Fritzbox eintragen, z. B. abc123.myfritz.net:443.")
    return m.group(1).lower(), int(m.group(2) or 443)


NO_TR064 = "Unter der Adresse antwortet etwas, aber nicht die Schnittstelle der Fritzbox (TR-064). Bitte Port und „Zugriff für Anwendungen zulassen“ prüfen."


def explain(host, err):
    """Verständliche Meldung, warum die Box nicht erreichbar ist."""
    s = str(err)
    try:
        v4 = {a[4][0] for a in socket.getaddrinfo(host, None, socket.AF_INET)}
    except OSError:
        v4 = set()
    if not v4:
        try:
            socket.getaddrinfo(host, None, socket.AF_INET6)
            return "Die Adresse gibt es nur als IPv6. Firebase erreicht nur Anschlüsse mit eigener IPv4-Adresse."
        except OSError:
            return "Die Adresse ist im Internet nicht bekannt. Bitte Schreibweise und MyFRITZ! prüfen."
    if "CERTIFICATE_VERIFY_FAILED" in s:
        return "Das Zertifikat der Fritzbox ist nicht vertrauenswürdig. Bitte in der Fritzbox unter Internet → MyFRITZ!-Konto das Zertifikat von Let's Encrypt einschalten."
    if "HTTP 404" in s:
        return NO_TR064
    if "refused" in s:
        return "Der Port ist geschlossen. Bitte Port und Internetzugriff auf die Fritzbox prüfen."
    if "timed out" in s:
        return "Die Fritzbox antwortet nicht. Internet zu Hause weg, Port falsch oder Internetzugriff ausgeschaltet?"
    return "Die Fritzbox ist über das Internet nicht erreichbar."


# ---- Abfrage -------------------------------------------------------------------
_lock = threading.Lock()
_state = {"key": None, "col": None, "last": 0}


def collect(cfg):
    """Fragt die Box ab. Liefert (Auszug, falsches Kennwort?)."""
    key = json.dumps([cfg.get(k) for k in ("host", "port", "user", "password")])
    if _state["key"] != key:
        _state.update(key=key, col=fm.Collector(RemoteBox(cfg["host"], cfg["port"], cfg["user"], cfg["password"]), 30))
    col = _state["col"]
    bad = False
    try:
        if not col.box.services:
            col.model = col.box.discover()
        col.mesh_t = 0  # Zuordnung zum Repeater immer frisch holen
        col.poll()
    except fm.AuthError:
        bad = True
        _state["key"] = None
        col.latest = {"ok": False, "t": 1, "model": col.model, "error": "Die Fritzbox lehnt die Anmeldung ab. Der Admin muss die Zugangsdaten neu eintragen. "
                      "Der Benutzer braucht „Zugang auch aus dem Internet“ und „FRITZ!Box Einstellungen“."}
    except fm.Unreachable as e:
        col.box.services = {}
        col.latest = {"ok": False, "t": 1, "model": col.model, "error": explain(cfg["host"], e), "deviceLog": col.log_cache}
    except ET.ParseError:
        col.box.services = {}
        col.latest = {"ok": False, "t": 1, "model": col.model, "error": NO_TR064}
    finally:
        col.box.opener.close()
    return fm.cloud_payload(col), bad


def publish(cfg):
    out, bad = collect(cfg)
    _state["last"] = time.time()
    db("app/d/fritz-box", "PUT", dict(out, src="cloud", o=cfg["uid"], t={".sv": "timestamp"}))
    return out, bad


def run(body, token):
    what = body.get("do")
    if what == "refresh":
        if not may_read("app/d/fritz-box", token):
            return 403, {"ok": False, "error": "Kein Zugriff."}
        with _lock:
            if time.time() - _state["last"] < MIN_AGE:
                return 200, {"ok": True}
            cfg = db("fritzcfg")
            if not cfg:
                return 200, {"ok": False, "error": "Es sind keine Zugangsdaten hinterlegt."}
            if time.time() - (cfg.get("bad") or 0) < BAD_PAUSE:
                return 200, {"ok": False, "error": "Die Zugangsdaten stimmen nicht mehr."}
            _out, bad = publish(cfg)
            if bad:
                db("fritzcfg", "PATCH", {"bad": int(time.time())})
            return 200, {"ok": True}
    if what not in ("save", "delete"):
        return 400, {"ok": False, "error": "Unbekannter Aufruf."}
    if not may_read("users", token):
        return 403, {"ok": False, "error": "Das darf nur der Admin."}
    uid = uid_of(token)
    with _lock:
        if what == "delete":
            db("fritzcfg", "DELETE")
            _state.update(key=None, col=None)
            db("app/d/fritz-box", "PUT", {"off": True, "o": uid})
            return 200, {"ok": True}
        try:
            host, port = parse_url(body.get("url"))
        except ValueError as e:
            return 200, {"ok": False, "error": str(e)}
        user, password = str(body.get("user") or "").strip()[:100], str(body.get("password") or "")[:200]
        if not user or not password:
            return 200, {"ok": False, "error": "Bitte Benutzername und Kennwort eingeben."}
        cfg = {"host": host, "port": port, "user": user, "password": password, "uid": uid}
        out, _bad = collect(cfg)
        if not out.get("ok"):
            return 200, {"ok": False, "error": out.get("error") or "Die Abfrage hat nicht geklappt."}
        db("fritzcfg", "PUT", cfg)
        db("app/d/fritz-box", "PUT", dict(out, src="cloud", o=uid, t={".sv": "timestamp"}))
        _state["last"] = time.time()
        return 200, {"ok": True, "model": out.get("model"), "devices": len(out.get("dev") or {}), "meshError": out.get("meshError")}


@functions_framework.http
def fritz(request):
    head = {"Access-Control-Allow-Origin": ORIGIN, "Vary": "Origin", "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8"}
    if request.method == "OPTIONS":
        return "", 204, dict(head, **{"Access-Control-Allow-Methods": "POST", "Access-Control-Allow-Headers": "Authorization, Content-Type", "Access-Control-Max-Age": "3600"})
    if request.method != "POST":
        return json.dumps({"ok": False}), 405, head
    token = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    body = request.get_json(silent=True)
    if token.count(".") != 2 or not isinstance(body, dict):
        return json.dumps({"ok": False, "error": "Nicht angemeldet."}, ensure_ascii=False), 401, head
    try:
        code, out = run(body, token)
    except Exception as e:  # keine Einzelheiten nach außen, nur die Art des Fehlers ins Protokoll
        print("Fehler: %s %s" % (type(e).__name__, getattr(e, "code", "")))
        code, out = 500, {"ok": False, "error": "Der Abruf ist fehlgeschlagen (%s). Bitte später erneut versuchen." % type(e).__name__}
    return json.dumps(out, ensure_ascii=False), code, head
