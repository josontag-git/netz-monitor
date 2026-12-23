#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fritzbox-Monitor: holt WLAN- und Leitungsdaten per TR-064 aus der Fritzbox
und zeigt sie zusammen mit CheckMySpeed im Browser an.

Start:  python3 fritz_monitor.py          (Anmeldung danach im Browser unter Einstellungen → „Fritzbox“)
        python3 fritz_monitor.py --demo   (zeigt Beispieldaten, ohne Fritzbox)

Nur Python-Standardbibliothek, keine Installation nötig.
Das Kennwort bleibt im Arbeitsspeicher. Nur wenn man es bei der Anmeldung ankreuzt, merkt sich das
Programm die Zugangsdaten in der Datei zugang.json in diesem Ordner und meldet sich beim Start selbst an.
Die Seite ist nur auf diesem Rechner erreichbar (127.0.0.1), außer man erlaubt beim Start
den Zugriff vom Handy (oder startet mit --lan).
"""

import argparse
import base64
import csv
import hashlib
import ipaddress
import json
import math
import os
import plistlib
import random
import re
import secrets
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape as xml_escape

VERSION = "2.4"
HERE = os.path.dirname(os.path.abspath(__file__))
HTML_FILE = os.path.join(HERE, "netz-monitor.html")
HISTORY_CSV = os.path.join(HERE, "fritz-verlauf.csv")
EVENTS_CSV = os.path.join(HERE, "fritz-ereignisse.csv")
LOGIN_FILE = os.path.join(HERE, "zugang.json")  # nur vorhanden, wenn „Zugangsdaten merken“ gewählt ist
HISTORY_MAX = 24 * 3600 // 5  # reicht für 24 h bei 5-s-Intervall
EVENTS_MAX = 500

SVC = "urn:dslforum-org:service:"


# ---------------------------------------------------------------------------
# TR-064-Client
# ---------------------------------------------------------------------------
class AuthError(Exception):
    pass


class Unreachable(Exception):
    pass


class TR064:
    def __init__(self, host, user, password, port=49000, timeout=8):
        self.host = host
        self.user = user
        self.model = ""
        self.base = "http://%s:%d" % (host, port)
        self.timeout = timeout
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, self.base, user, password)
        self.opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
        self.services = {}  # serviceType -> controlURL
        self.lock = threading.Lock()

    def discover(self):
        try:
            with self.opener.open(self.base + "/tr64desc.xml", timeout=self.timeout) as r:
                root = ET.fromstring(r.read())
        except urllib.error.HTTPError as e:
            raise Unreachable("Fritzbox antwortet mit HTTP %s auf /tr64desc.xml" % e.code)
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise Unreachable(str(getattr(e, "reason", e)))
        self.services = {}
        self.model = ""
        model = ""
        for el in root.iter():
            tag = el.tag.split("}")[-1]
            if tag == "service":
                st = cu = None
                for c in el:
                    ct = c.tag.split("}")[-1]
                    if ct == "serviceType":
                        st = (c.text or "").strip()
                    elif ct == "controlURL":
                        cu = (c.text or "").strip()
                if st and cu and st not in self.services:
                    self.services[st] = cu
            elif tag == "modelName" and not model:
                model = (el.text or "").strip()
        self.model = model
        return model

    def has(self, service):
        return (SVC + service) in self.services

    def call(self, service, action, **args):
        st = SVC + service
        url = self.services.get(st)
        if not url:
            raise KeyError("Dienst nicht vorhanden: " + service)
        body_args = "".join("<%s>%s</%s>" % (k, xml_escape(str(v)), k) for k, v in args.items())
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" '
            'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
            '<u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>' % (action, st, body_args, action)
        ).encode("utf-8")
        req = urllib.request.Request(
            self.base + url,
            data=body,
            headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": '"%s#%s"' % (st, action)},
        )
        with self.lock:
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    data = r.read()
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise AuthError("Benutzername oder Kennwort falsch, oder dem Benutzer fehlt das Recht „FRITZ!Box Einstellungen“")
                detail = ""
                try:
                    detail = _soap_error(e.read())
                except Exception:
                    pass
                raise RuntimeError("%s/%s: HTTP %s %s" % (service, action, e.code, detail))
            except (urllib.error.URLError, socket.timeout, OSError) as e:
                raise Unreachable(str(getattr(e, "reason", e)))
        root = ET.fromstring(data)
        out = {}
        for el in root.iter():
            if el.tag.split("}")[-1] == action + "Response":
                for c in el:
                    out[c.tag.split("}")[-1]] = c.text if c.text is not None else ""
                break
        return out

    def fetch_path(self, path):
        url = path if path.startswith("http") else self.base + path
        with self.lock:
            with self.opener.open(url, timeout=self.timeout) as r:
                return r.read()


def _soap_error(data):
    root = ET.fromstring(data)
    code = desc = ""
    for el in root.iter():
        t = el.tag.split("}")[-1]
        if t == "errorCode":
            code = el.text or ""
        elif t == "errorDescription":
            desc = el.text or ""
    return ("(%s %s)" % (code, desc)).strip()


def _int(v, default=None):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Datensammler
# ---------------------------------------------------------------------------
LOG_KEYWORDS = re.compile(
    r"internet|dsl|ppp|getrennt|zwangstrennung|verbindung|leitung|kabel|glasfaser|lte|5g|mobilfunk|"
    r"wlan|wi-fi|funk|neustart|synchron|störung|stoerung|nicht verfügbar|fehlgeschlagen",
    re.I,
)
LOG_SKIP = re.compile(r"benutzeroberfläche|anmeldung an der|kennwort|telefonie|anruf|smart ?home|push service", re.I)
LOG_BAD = re.compile(
    r"getrennt|zwangstrennung|antwortet nicht|nicht verfügbar|fehlgeschlagen|gestört|störung|unterbrochen|"
    r"keine verbindung|abgebrochen|timeout|zeitüberschreitung|ausgefallen|verloren|ist nicht",
    re.I,
)
LOG_GOOD = re.compile(r"erfolgreich|hergestellt|ist verfügbar|wiederhergestellt|synchronisiert|verbunden", re.I)
LOG_LINE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{2,4})\s+(\d{2}):(\d{2}):(\d{2})\s+(.*)$")


def parse_device_log(text):
    entries = []
    for line in (text or "").splitlines():
        line = line.strip()
        m = LOG_LINE.match(line)
        if not m:
            continue
        d, mo, y, h, mi, s, msg = m.groups()
        y = int(y)
        if y < 100:
            y += 2000
        try:
            t = datetime(y, int(mo), int(d), int(h), int(mi), int(s)).timestamp()
        except ValueError:
            continue
        if not LOG_KEYWORDS.search(msg) or LOG_SKIP.search(msg):
            continue
        kind = "bad" if LOG_BAD.search(msg) else ("good" if LOG_GOOD.search(msg) else "info")
        entries.append({"t": int(t * 1000), "text": msg, "kind": kind, "src": "Fritzbox-Protokoll"})
    entries.sort(key=lambda e: e["t"], reverse=True)
    return entries[:150]


def _norm_mac(m):
    return (m or "").strip().upper().replace("-", ":")


def _rcpi_dbm(v):
    """RCPI (0..220, 255 = unbekannt) in dBm umrechnen."""
    v = _int(v)
    if v is None or v < 0 or v > 220:
        return None
    return round(v / 2 - 110)


def _iface_band(name):
    n = (name or "").upper()
    if ":6G" in n:
        return "6 GHz"
    if ":5G" in n:
        return "5 GHz"
    if ":2G" in n:
        return "2,4 GHz"
    return ""


def parse_mesh(data):
    """Wertet die Mesh-Liste der Fritzbox aus (JSON von X_AVM-DE_GetMeshListPath).

    Liefert ein Verzeichnis, mit dem sich zu jeder MAC-Adresse der Zugangspunkt
    (Fritzbox oder Repeater) bestimmen lässt."""
    nodes = {}
    ifaces = {}   # Schnittstellen-uid -> (Knoten, Schnittstelle)
    by_mac = {}   # MAC -> Knoten-uid
    for n in data.get("nodes") or []:
        uid = n.get("uid")
        if not uid:
            continue
        nodes[uid] = n
        for itf in n.get("node_interfaces") or []:
            if itf.get("uid"):
                ifaces[itf["uid"]] = (n, itf)
            mac = _norm_mac(itf.get("mac_address"))
            if mac and mac != "00:00:00:00:00:00":
                by_mac.setdefault(mac, uid)
    return {"nodes": nodes, "ifaces": ifaces, "byMac": by_mac}


def _is_ap(node):
    return node.get("mesh_role") in ("master", "slave") or bool(node.get("is_meshed"))


def _node_label(node):
    name = (node.get("device_name") or "").strip()
    model = (node.get("device_model") or "").strip()
    if node.get("mesh_role") == "master" and (not name or name.lower() == "fritz.box"):
        return model or "Fritzbox"
    return name or model or "Unbekanntes Gerät"


def _links(node, mesh):
    """Alle aktiven Verbindungen eines Knotens: (eigene Schnittstelle, Gegenknoten, Gegenschnittstelle, Link)."""
    out = []
    for itf in node.get("node_interfaces") or []:
        for ln in itf.get("node_links") or []:
            if (ln.get("state") or "").upper() != "CONNECTED":
                continue
            other_uid = ln.get("node_2_uid") if ln.get("node_1_uid") == node.get("uid") else ln.get("node_1_uid")
            other_if_uid = ln.get("node_interface_2_uid") if ln.get("node_1_uid") == node.get("uid") else ln.get("node_interface_1_uid")
            other = mesh["nodes"].get(other_uid)
            if not other or other is node:
                continue
            oif = (mesh["ifaces"].get(other_if_uid) or (None, {}))[1]
            out.append((itf, other, oif, ln))
    return out


def mesh_access(mesh, mac):
    """Über welchen Zugangspunkt ist das Gerät mit dieser MAC verbunden?"""
    if not mesh or not mac:
        return None
    uid = mesh["byMac"].get(_norm_mac(mac))
    node = mesh["nodes"].get(uid) if uid else None
    if not node:
        return None
    links = _links(node, mesh)
    if not links:
        return {"found": True, "connected": False, "device": node.get("device_name") or ""}
    # bevorzugt die Verbindung zu einem Mesh-Gerät (Fritzbox/Repeater)
    links.sort(key=lambda x: (not _is_ap(x[1]), (x[3].get("type") or x[0].get("type") or "") != "WLAN"))
    itf, ap, apif, ln = links[0]
    kind = (ln.get("type") or itf.get("type") or "").upper()
    rates = [_int(ln.get(k)) for k in ("cur_data_rate_rx", "cur_data_rate_tx")]
    rates = [r for r in rates if r]
    dbms = [_rcpi_dbm(ln.get(k)) for k in ("rx_rcpi", "tx_rcpi")]
    dbms = [d for d in dbms if d is not None]
    res = {
        "found": True, "connected": True,
        "device": node.get("device_name") or "",
        "name": _node_label(ap),
        "model": ap.get("device_model") or "",
        "role": {"master": "box", "slave": "repeater"}.get(ap.get("mesh_role"), "other"),
        "conn": "WLAN" if kind == "WLAN" else "LAN",
        "band": _iface_band(apif.get("name")) if kind == "WLAN" else "",
        "ssid": (apif.get("ssid") or "") if kind == "WLAN" else "",
        "channel": _int(apif.get("current_channel")) if kind == "WLAN" else None,
        "dbm": max(dbms) if dbms else None,
        "rate": round(max(rates) / 1000) if rates else None,
        "port": (apif.get("name") or "") if kind != "WLAN" else "",
    }
    # Wie hängt ein Repeater selbst an der Fritzbox?
    if res["role"] == "repeater":
        for _itf, up, _uif, uln in _links(ap, mesh):
            if up.get("mesh_role") == "master":
                ut = (uln.get("type") or _itf.get("type") or "").upper()
                res["uplink"] = "WLAN" if ut == "WLAN" else "LAN"
                res["uplinkBand"] = _iface_band(_uif.get("name")) if ut == "WLAN" else ""
                break
    return res


def dev_id(mac):
    """Kennung eines Geräts ohne seine MAC-Adresse (für die Datenbank)."""
    return hashlib.sha256(("cms:" + _norm_mac(mac)).encode()).hexdigest()[:12] if mac else ""


def mesh_devices(mesh):
    """Alle gerade verbundenen Geräte mit ihrem Zugangspunkt: {Kennung: Zugang}."""
    out = {}
    for n in (mesh or {}).get("nodes", {}).values():
        if _is_ap(n):
            continue
        mac = next((m for m in (_norm_mac(i.get("mac_address")) for i in n.get("node_interfaces") or [])
                    if m and m != "00:00:00:00:00:00"), "")
        a = mesh_access(mesh, mac)
        if a and a.get("connected") and len(out) < 150:
            out[dev_id(mac)] = a
    return out


def mesh_aps(mesh):
    """Fritzbox und Repeater im Mesh, mit Anzahl verbundener Geräte."""
    out = []
    if not mesh:
        return out
    for n in mesh["nodes"].values():
        if not _is_ap(n):
            continue
        clients = sum(1 for _i, o, _oi, _l in _links(n, mesh) if not _is_ap(o))
        out.append({"name": _node_label(n), "model": n.get("device_model") or "",
                    "role": "box" if n.get("mesh_role") == "master" else "repeater", "clients": clients})
    out.sort(key=lambda x: (x["role"] != "box", x["name"].lower()))
    return out


def parse_host_list(xml_bytes):
    """Hostliste (X_AVM-DE_GetHostListPath) -> {IP: {mac, name, iface}}."""
    out = {}
    root = ET.fromstring(xml_bytes)
    for item in root.iter():
        if item.tag.split("}")[-1] != "Item":
            continue
        f = {c.tag.split("}")[-1]: (c.text or "").strip() for c in item}
        ip = f.get("IPAddress")
        if ip:
            out[ip] = {"mac": _norm_mac(f.get("MACAddress")), "name": f.get("HostName", ""),
                       "iface": f.get("InterfaceType", ""), "active": f.get("Active") == "1"}
    return out


def band_label(raw, channel):
    raw = (raw or "").lower()
    if "6" in raw and "ghz" in raw or raw.startswith("6"):
        return "6 GHz"
    if raw.startswith("5"):
        return "5 GHz"
    if raw.startswith("2"):
        return "2,4 GHz"
    if channel:
        return "2,4 GHz" if channel <= 14 else "5 GHz"
    return ""


class Collector:
    def __init__(self, box, interval):
        self.box = box
        self.interval = interval
        self.latest = {"ok": False, "error": "Noch keine Daten", "t": 0}
        self.history = deque(maxlen=HISTORY_MAX)
        self.events = deque(maxlen=EVENTS_MAX)
        self.data_lock = threading.Lock()
        self.hostnames = {}
        self.hostnames_t = 0
        self.self_ip = ""
        self.model = ""
        self.prev_conn = None
        self.prev_uptime = None
        self.unreachable_since = None
        self.log_cache = []
        self.log_t = 0
        self.log_error = ""
        self.stop = threading.Event()
        self.unsupported = set()
        self.mesh, self.mesh_t, self.mesh_error = None, 0, ""
        self.hosts_by_ip, self.hosts_t = {}, 0
        self.prev_ap = None
        self.wake = threading.Event()
        self.login_lock = threading.Lock()

    # -- Anmeldung zur Laufzeit (aus dem Browser) ---------------------------
    def set_box(self, box):
        with self.data_lock:
            self.box = box
            self.model = box.model
            self.hostnames, self.hostnames_t = {}, 0
            self.self_ip = ""
            self.prev_conn = self.prev_uptime = self.unreachable_since = None
            self.log_cache, self.log_t, self.log_error = [], 0, ""
            self.unsupported = set()
            self.mesh, self.mesh_t, self.mesh_error = None, 0, ""
            self.hosts_by_ip, self.hosts_t = {}, 0
            self.prev_ap = None
            self.latest = {"ok": False, "t": int(time.time() * 1000), "error": "Daten werden geholt …", "loading": True}
        self.add_event("Angemeldet an %s (%s)" % (box.model or "Fritzbox", box.host), "info")
        self.wake.set()

    def clear_box(self):
        with self.data_lock:
            had = self.box is not None
            self.box = None
            self.latest = {"ok": False, "t": int(time.time() * 1000), "needLogin": True, "error": "Nicht angemeldet"}
        if had:
            self.add_event("Abgemeldet", "info")

    # -- Hilfsfunktionen ----------------------------------------------------
    def _try(self, errors, service, action, **args):
        if not self.box.has(service) or (service, action) in self.unsupported:
            return None
        try:
            return self.box.call(service, action, **args)
        except (AuthError, Unreachable):
            raise
        except Exception as e:
            if "Invalid Action" in str(e) or "(401 " in str(e):
                self.unsupported.add((service, action))  # Fritzbox kennt diese Abfrage nicht
            errors.append(str(e))
            return None

    def _detect_self_ip(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((self.box.host, 49000))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except OSError:
            return ""

    def add_event(self, text, kind, t=None):
        ev = {"t": int((t or time.time()) * 1000), "text": text, "kind": kind, "src": "Monitor"}
        with self.data_lock:
            self.events.appendleft(ev)
        try:
            new = not os.path.exists(EVENTS_CSV)
            with open(EVENTS_CSV, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                if new:
                    w.writerow(["Zeitpunkt", "Art", "Ereignis"])
                w.writerow([datetime.fromtimestamp(ev["t"] / 1000).strftime("%d.%m.%Y %H:%M:%S"),
                            {"bad": "Störung", "good": "wieder ok"}.get(kind, "Info"), text])
        except OSError:
            pass
        print("  [%s] %s" % (datetime.now().strftime("%H:%M:%S"), text))

    # -- Abfrage ------------------------------------------------------------
    def poll(self):
        errors = []
        now = time.time()
        snap = {"ok": True, "t": int(now * 1000), "model": self.model, "errors": errors}

        info = self._try(errors, "DeviceInfo:1", "GetInfo") or {}
        snap["device"] = {
            "model": info.get("NewModelName") or self.model,
            "firmware": info.get("NewSoftwareVersion", ""),
            "uptime": _int(info.get("NewUpTime")),
        }

        # Internetverbindung: PPP (DSL) oder IP (Kabel, Glasfaser, LTE, Router-Kaskade)
        conn = None
        for svc in ("WANPPPConnection:1", "WANIPConnection:1"):
            r = self._try(errors, svc, "GetStatusInfo")
            if r and r.get("NewConnectionStatus"):
                cand = {
                    "type": "PPP" if svc.startswith("WANPPP") else "IP",
                    "status": r.get("NewConnectionStatus"),
                    "uptime": _int(r.get("NewUptime")),
                    "lastError": r.get("NewLastConnectionError", ""),
                    "_svc": svc,
                }
                if conn is None or (cand["status"] == "Connected" and conn["status"] != "Connected"):
                    conn = cand
        if conn:
            ip = self._try(errors, conn.pop("_svc"), "GetExternalIPAddress") or {}
            conn["externalIp"] = ip.get("NewExternalIPAddress", "")
        snap["connection"] = conn

        link = self._try(errors, "WANCommonInterfaceConfig:1", "GetCommonLinkProperties") or {}
        addon = self._try(errors, "WANCommonInterfaceConfig:1", "GetAddonInfos") or {}
        snap["link"] = {
            "accessType": link.get("NewWANAccessType", ""),
            "physical": link.get("NewPhysicalLinkStatus", ""),
            "maxDown": _int(link.get("NewLayer1DownstreamMaxBitRate")),
            "maxUp": _int(link.get("NewLayer1UpstreamMaxBitRate")),
            "rateDown": _int(addon.get("NewByteReceiveRate")),
            "rateUp": _int(addon.get("NewByteSendRate")),
        }

        dsl = None
        d = self._try(errors, "WANDSLInterfaceConfig:1", "GetInfo")
        if d and d.get("NewStatus"):
            stats = self._try(errors, "WANDSLInterfaceConfig:1", "GetStatisticsTotal") or {}
            dsl = {
                "status": d.get("NewStatus"),
                "down": _int(d.get("NewDownstreamCurrRate")),
                "up": _int(d.get("NewUpstreamCurrRate")),
                "downMax": _int(d.get("NewDownstreamMaxRate")),
                "upMax": _int(d.get("NewUpstreamMaxRate")),
                "snrDown": _int(d.get("NewDownstreamNoiseMargin")),
                "snrUp": _int(d.get("NewUpstreamNoiseMargin")),
                "attDown": _int(d.get("NewDownstreamAttenuation")),
                "attUp": _int(d.get("NewUpstreamAttenuation")),
                "crc": _int(stats.get("NewCRCErrors")),
                "fec": _int(stats.get("NewFECErrors")),
                "es": _int(stats.get("NewErroredSecs")),
                "ses": _int(stats.get("NewSeverelyErroredSecs")),
            }
        snap["dsl"] = dsl

        # WLAN-Netze und Geräte
        if now - self.hostnames_t > 300:
            self.hostnames = {}
            self.hostnames_t = now
        self.self_ip = self._detect_self_ip() or self.self_ip  # kann sich beim Wechsel WLAN/Kabel ändern
        snap["selfIp"] = self.self_ip
        networks, devices = [], []
        for n in range(1, 5):
            svc = "WLANConfiguration:%d" % n
            if not self.box.has(svc):
                continue
            wi = self._try(errors, svc, "GetInfo")
            if not wi:
                continue
            ext = self._try(errors, svc, "X_AVM-DE_GetWLANExtInfo") or {}
            channel = _int(wi.get("NewChannel"))
            raw_band = ""
            for src in (wi, ext):
                for k, v in src.items():
                    if "FrequencyBand" in k and v:
                        raw_band = v
            enabled = wi.get("NewEnable") == "1"
            net = {
                "index": n,
                "ssid": wi.get("NewSSID", ""),
                "enabled": enabled,
                "status": wi.get("NewStatus", ""),
                "channel": channel,
                "standard": wi.get("NewStandard", ""),
                "band": band_label(raw_band, channel),
                "devices": 0,
            }
            if enabled:
                ta = self._try(errors, svc, "GetTotalAssociations") or {}
                count = _int(ta.get("NewTotalAssociations"), 0)
                net["devices"] = count
                for i in range(min(count, 64)):
                    a = self._try(errors, svc, "GetGenericAssociatedDeviceInfo", NewAssociatedDeviceIndex=i)
                    if not a:
                        continue
                    mac = a.get("NewAssociatedDeviceMACAddress", "")
                    ipaddr = a.get("NewAssociatedDeviceIPAddress", "")
                    devices.append({
                        "name": self._hostname(errors, mac),
                        "mac": mac,
                        "ip": ipaddr,
                        "signal": _int(a.get("NewX_AVM-DE_SignalStrength")),
                        "speed": _int(a.get("NewX_AVM-DE_Speed")),
                        "band": net["band"],
                        "ssid": net["ssid"],
                        "self": bool(ipaddr) and ipaddr == self.self_ip,
                    })
            networks.append(net)
        devices.sort(key=lambda x: (not x["self"], -(x["signal"] or 0)))
        snap["wlan"] = networks
        snap["devices"] = devices
        me = next((x for x in devices if x["self"]), None)
        snap["self"] = me

        # Über welchen Zugangspunkt (Fritzbox / Repeater) hängt dieser Rechner?
        self._refresh_mesh(errors, now)
        snap["access"] = self.access_for(self.self_ip, devices)
        snap["meshAps"] = mesh_aps(self.mesh)
        acc = snap["access"]
        ap_key = "%s|%s|%s" % (acc.get("name"), acc.get("conn"), acc.get("band")) if acc and acc.get("connected") and not acc.get("fallback") else None
        if ap_key and self.prev_ap and ap_key != self.prev_ap:
            how = acc["conn"] + (" " + acc["band"] if acc.get("band") else "")
            self.add_event("Dieser Rechner ist jetzt über %s verbunden (%s)" % (acc["name"], how), "info")
        if ap_key:
            self.prev_ap = ap_key
        if self.mesh_error:
            snap["meshError"] = self.mesh_error

        # Ereignisprotokoll der Fritzbox (jede Minute)
        if now - self.log_t > 60:
            self.log_t = now
            self.log_cache, self.log_error = self._read_device_log(errors)

        self._track(snap)
        with self.data_lock:
            snap["events"] = list(self.events)
            self.latest = snap
            point = {
                "t": snap["t"],
                "online": bool(conn and conn["status"] == "Connected"),
                "signal": me["signal"] if me else None,
                "speed": me["speed"] if me else None,
                "rxRate": snap["link"]["rateDown"],
                "txRate": snap["link"]["rateUp"],
                "dslDown": dsl["down"] if dsl else None,
                "snr": dsl["snrDown"] if dsl else None,
            }
            self.history.append(point)
        self._write_history(point)

    def _refresh_mesh(self, errors, now):
        if now - self.hosts_t > 60:
            self.hosts_t = now
            p = self._try([], "Hosts:1", "X_AVM-DE_GetHostListPath")
            path = (p or {}).get("NewX_AVM-DE_HostListPath")
            if path:
                try:
                    self.hosts_by_ip = parse_host_list(self.box.fetch_path(path))
                except Exception as e:
                    errors.append("Hostliste: %s" % e)
        if now - self.mesh_t > 9:  # bei jeder Abfrage, damit ein Wechsel des Repeaters schnell auffällt
            self.mesh_t = now
            p = self._try([], "Hosts:1", "X_AVM-DE_GetMeshListPath")
            path = (p or {}).get("NewX_AVM-DE_MeshListPath")
            if not path:
                self.mesh, self.mesh_error = None, "Die Fritzbox liefert keine Mesh-Übersicht (FRITZ!OS 7 oder neuer nötig)."
                return
            try:
                self.mesh = parse_mesh(json.loads(self.box.fetch_path(path).decode("utf-8", "replace")))
                self.mesh_error = ""
            except Exception as e:
                self.mesh, self.mesh_error = None, "Mesh-Übersicht nicht lesbar: %s" % e

    def _mac_for_ip(self, ip):
        h = self.hosts_by_ip.get(ip)
        if h and h.get("mac"):
            return h["mac"]
        if self.box is None:
            return ""
        r = self._try([], "Hosts:1", "X_AVM-DE_GetSpecificHostEntryByIP", NewIPAddress=ip) or {}
        mac = _norm_mac(r.get("NewMACAddress"))
        if mac:
            self.hosts_by_ip[ip] = {"mac": mac, "name": r.get("NewHostName", ""), "iface": r.get("NewInterfaceType", ""), "active": True}
        return mac

    def access_for(self, ip, devices=None):
        """Zugangspunkt für eine IP: aus der Mesh-Liste, sonst aus den WLAN-Daten der Box."""
        if not ip:
            return None
        try:
            mac = self._mac_for_ip(ip)
        except Exception:
            mac = ""
        acc = mesh_access(self.mesh, mac) if mac else None
        if acc and acc.get("connected"):
            acc["ip"] = ip
            acc["id"] = dev_id(mac)
            return acc
        # Ersatz ohne Mesh-Liste: direkt an der Fritzbox im WLAN?
        d = next((x for x in (devices or []) if x.get("ip") == ip), None)
        model = (self.latest.get("device") or {}).get("model") if isinstance(self.latest, dict) else ""
        if d:
            return {"found": True, "connected": True, "ip": ip, "name": model or self.model or "Fritzbox", "role": "box",
                    "conn": "WLAN", "band": d.get("band", ""), "ssid": d.get("ssid", ""), "rate": d.get("speed"),
                    "dbm": None, "fallback": True, "id": dev_id(d.get("mac")), "device": d.get("name") or ""}
        h = self.hosts_by_ip.get(ip) or {}
        if h.get("iface") == "Ethernet":
            return {"found": True, "connected": True, "ip": ip, "name": "", "role": "unknown", "conn": "LAN", "fallback": True}
        return {"found": False, "ip": ip}

    def _hostname(self, errors, mac):
        if not mac:
            return ""
        if mac in self.hostnames:
            return self.hostnames[mac]
        r = self._try(errors, "Hosts:1", "GetSpecificHostEntry", NewMACAddress=mac) or {}
        name = r.get("NewHostName", "")
        self.hostnames[mac] = name
        return name

    def _read_device_log(self, errors):
        text = None
        r = self._try([], "DeviceInfo:1", "GetDeviceLog")
        if r and r.get("NewDeviceLog"):
            text = r["NewDeviceLog"]
        else:
            p = self._try([], "DeviceInfo:1", "X_AVM-DE_GetDeviceLogPath")
            path = (p or {}).get("NewDeviceLogPath")
            if path:
                try:
                    raw = self.box.fetch_path(path).decode("utf-8", "replace")
                    text = _log_from_any(raw)
                except Exception as e:
                    errors.append("Ereignisprotokoll: %s" % e)
        if text is None:
            return [], "Das Ereignisprotokoll der Fritzbox ließ sich nicht lesen."
        return parse_device_log(text), ""

    def _track(self, snap):
        conn = snap.get("connection")
        if self.unreachable_since:
            dur = time.time() - self.unreachable_since
            self.add_event("Fritzbox wieder erreichbar (war %s weg)" % fmt_dur(dur), "good")
            self.unreachable_since = None
        if conn:
            st, up = conn["status"], conn["uptime"]
            if self.prev_conn is None and st != "Connected":
                self.add_event("Internet beim Start nicht verbunden (Status: %s)" % st, "bad")
            elif self.prev_conn is not None and st != self.prev_conn:
                if st == "Connected":
                    self.add_event("Internet wieder verbunden", "good")
                else:
                    err = conn.get("lastError") or ""
                    self.add_event("Internet getrennt (Status: %s%s)" % (st, ", " + err if err and err != "ERROR_NONE" else ""), "bad")
            elif (st == "Connected" and self.prev_uptime is not None and up is not None
                  and up + self.interval * 2 < self.prev_uptime):
                self.add_event("Internetverbindung wurde neu aufgebaut (zwischendurch kurz unterbrochen)", "bad")
            self.prev_conn, self.prev_uptime = st, up
        snap["deviceLog"] = self.log_cache
        snap["deviceLogError"] = self.log_error

    def _write_history(self, p):
        try:
            new = not os.path.exists(HISTORY_CSV)
            with open(HISTORY_CSV, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                if new:
                    w.writerow(["Zeitpunkt", "Internet", "WLAN-Signal dieses Rechners", "WLAN-Tempo dieses Rechners (Mbit/s)",
                                "Empfangen (kbit/s)", "Gesendet (kbit/s)", "DSL Sync Down (kbit/s)", "Störabstand Down (dB)"])
                kb = lambda v: "" if v is None else str(round(v * 8 / 1000))
                w.writerow([
                    datetime.fromtimestamp(p["t"] / 1000).strftime("%d.%m.%Y %H:%M:%S"),
                    "online" if p["online"] else "offline",
                    "" if p["signal"] is None else p["signal"],
                    "" if p["speed"] is None else p["speed"],
                    kb(p["rxRate"]), kb(p["txRate"]),
                    "" if p["dslDown"] is None else p["dslDown"],
                    "" if p["snr"] is None else str(p["snr"] / 10).replace(".", ","),
                ])
        except OSError:
            pass

    def mark_unreachable(self, msg):
        if not self.unreachable_since:
            self.unreachable_since = time.time()
            self.add_event("Fritzbox nicht erreichbar (WLAN des Rechners weg oder Box neu gestartet)", "bad")
        with self.data_lock:
            self.latest = {"ok": False, "t": int(time.time() * 1000), "error": "Fritzbox nicht erreichbar: " + msg,
                           "events": list(self.events), "model": self.model}
            self.history.append({"t": int(time.time() * 1000), "online": False, "signal": None, "speed": None,
                                 "rxRate": None, "txRate": None, "dslDown": None, "snr": None, "unreachable": True})

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            pause = self.interval
            self.wake.clear()
            box = self.box
            if box is None:
                with self.data_lock:
                    self.latest = {"ok": False, "t": int(time.time() * 1000), "needLogin": True, "error": "Nicht angemeldet"}
                self.wake.wait(2)
                continue
            try:
                if not self.box.services:
                    self.model = self.box.discover()
                self.poll()
            except Unreachable as e:
                self.box.services = {}
                self.mark_unreachable(str(e))
            except AuthError as e:
                pause = max(300, self.interval)  # sonst sperrt die Fritzbox nach vielen Fehlversuchen
                with self.data_lock:
                    self.latest = {"ok": False, "t": int(time.time() * 1000), "error": str(e), "events": list(self.events)}
            except Exception as e:  # nie abstürzen, Fehler anzeigen
                with self.data_lock:
                    self.latest = {"ok": False, "t": int(time.time() * 1000), "error": "Unerwarteter Fehler: %s" % e,
                                   "events": list(self.events)}
            self.wake.wait(max(1.0, pause - (time.time() - t0)))

    def snapshot(self, since=0, viewer_ip=""):
        with self.data_lock:
            data = dict(self.latest)
            data["events"] = list(self.events)
            data["history"] = [p for p in self.history if p["t"] > since]
            data["interval"] = self.interval
            data["version"] = VERSION
            data["bridge"] = True
            data["loggedIn"] = self.box is not None
            data["host"] = self.box.host if self.box is not None else ""
            data["user"] = self.box.user if self.box is not None else ""
        data["cloud"] = CLOUD.status() if CLOUD else None
        data["saved"] = os.path.exists(LOGIN_FILE)
        # Wird die Seite von einem anderen Gerät im WLAN (z. B. Handy) geöffnet,
        # gilt dieses Gerät als „dieses Gerät“.
        devs = data.get("devices")
        if viewer_ip and viewer_ip not in ("127.0.0.1", "::1") and devs:
            devs = [dict(x, self=(x.get("ip") == viewer_ip)) for x in devs]
            devs.sort(key=lambda x: (not x["self"], -(x.get("signal") or 0)))
            data["devices"] = devs
            data["self"] = next((x for x in devs if x["self"]), None)
            data["viewerIsOther"] = True
        if viewer_ip and viewer_ip not in ("127.0.0.1", "::1") and data.get("ok") and self.box is not None:
            try:
                data["access"] = self.access_for(viewer_ip, data.get("devices"))
            except Exception:
                pass
        return data


def _log_from_any(raw):
    raw = raw.strip()
    if raw.startswith("{") or raw.startswith("["):
        try:
            obj = json.loads(raw)
            lines = []
            items = obj if isinstance(obj, list) else obj.get("data") or obj.get("log") or obj.get("mq_log") or []
            for it in items:
                if isinstance(it, list):
                    lines.append(" ".join(str(x) for x in it[:3]))
                elif isinstance(it, dict):
                    lines.append("%s %s %s" % (it.get("date", ""), it.get("time", ""), it.get("msg", "")))
                else:
                    lines.append(str(it))
            return "\n".join(lines)
        except ValueError:
            pass
    if raw.startswith("<"):
        try:
            root = ET.fromstring(raw)
            return "\n".join((el.text or "").strip() for el in root.iter() if el.text and el.text.strip())
        except ET.ParseError:
            pass
    return raw


def fmt_dur(sec):
    sec = int(sec)
    if sec < 60:
        return "%d s" % sec
    if sec < 3600:
        return "%d min %d s" % (sec // 60, sec % 60)
    return "%d h %d min" % (sec // 3600, (sec % 3600) // 60)


# ---------------------------------------------------------------------------
# Demo-Modus (Beispieldaten, ohne Fritzbox)
# ---------------------------------------------------------------------------
class DemoBox:
    host, user, model, services = "fritz.box", "demo", "FRITZ!Box 7590 AX (Demo)", {"demo": "/"}


class DemoCollector(Collector):
    def __init__(self, interval):
        super().__init__(None, interval)
        self.model = "FRITZ!Box 7590 AX (Demo)"
        self.k = 0
        self.box = DemoBox()
        base = time.time()
        for i in range(120, 0, -1):
            t = base - i * interval
            self.history.append(self._point(t, i))
        self.events.appendleft({"t": int((base - 3600) * 1000), "text": "Internet getrennt (Status: Disconnected)", "kind": "bad", "src": "Monitor"})
        self.events.appendleft({"t": int((base - 3540) * 1000), "text": "Internet wieder verbunden", "kind": "good", "src": "Monitor"})

    def _point(self, t, i):
        sig = int(55 + 12 * math.sin(i / 9) + random.uniform(-4, 4))
        return {"t": int(t * 1000), "online": True, "signal": sig, "speed": int(300 + sig * 6),
                "rxRate": int(random.uniform(20e3, 3e6)), "txRate": int(random.uniform(5e3, 4e5)),
                "dslDown": 109000, "snr": 62}

    def set_box(self, box):
        self.box = DemoBox()

    def clear_box(self):
        self.box = DemoBox()  # Demo bleibt immer „angemeldet“

    def run(self):
        while not self.stop.is_set():
            if self.box is None:
                self.box = DemoBox()
            self.k += 1
            now = time.time()
            p = self._point(now, self.k)
            with self.data_lock:
                self.history.append(p)
                ts = lambda m: int((now - m * 60) * 1000)
                self.latest = {
                    "ok": True, "t": p["t"], "model": self.model, "errors": [], "demo": True,
                    "device": {"model": self.model, "firmware": "7.62", "uptime": 864000 + self.k * self.interval},
                    "connection": {"type": "PPP", "status": "Connected", "uptime": 3540 + self.k * self.interval,
                                   "lastError": "ERROR_NONE", "externalIp": "203.0.113.17"},
                    "link": {"accessType": "DSL", "physical": "Up", "maxDown": 109_000_000, "maxUp": 42_000_000,
                             "rateDown": p["rxRate"], "rateUp": p["txRate"]},
                    "dsl": {"status": "Up", "down": 109000, "up": 42000, "downMax": 128000, "upMax": 46000,
                            "snrDown": 62, "snrUp": 81, "attDown": 14, "attUp": 9, "crc": 37, "fec": 1203, "es": 12, "ses": 0},
                    "selfIp": "192.168.178.23",
                    "wlan": [
                        {"index": 1, "ssid": "FRITZ!Box 7590 AX", "enabled": True, "status": "Up", "channel": 6, "standard": "ax", "band": "2,4 GHz", "devices": 3},
                        {"index": 2, "ssid": "FRITZ!Box 7590 AX", "enabled": True, "status": "Up", "channel": 44, "standard": "ax", "band": "5 GHz", "devices": 2},
                        {"index": 3, "ssid": "FRITZ!Box Gastzugang", "enabled": False, "status": "Disabled", "channel": 6, "standard": "ax", "band": "2,4 GHz", "devices": 0},
                    ],
                    "devices": [
                        {"name": "Jos-Laptop", "mac": "AA:BB:CC:00:00:01", "ip": "192.168.178.23", "signal": p["signal"], "speed": p["speed"], "band": "5 GHz", "ssid": "FRITZ!Box 7590 AX", "self": True},
                        {"name": "Handy", "mac": "AA:BB:CC:00:00:02", "ip": "192.168.178.31", "signal": 71, "speed": 864, "band": "5 GHz", "ssid": "FRITZ!Box 7590 AX", "self": False},
                        {"name": "Fernseher", "mac": "AA:BB:CC:00:00:03", "ip": "192.168.178.40", "signal": 48, "speed": 144, "band": "2,4 GHz", "ssid": "FRITZ!Box 7590 AX", "self": False},
                        {"name": "Drucker", "mac": "AA:BB:CC:00:00:04", "ip": "192.168.178.45", "signal": 22, "speed": 58, "band": "2,4 GHz", "ssid": "FRITZ!Box 7590 AX", "self": False},
                        {"name": "", "mac": "AA:BB:CC:00:00:05", "ip": "192.168.178.52", "signal": 39, "speed": 72, "band": "2,4 GHz", "ssid": "FRITZ!Box 7590 AX", "self": False},
                    ],
                    "self": None,
                    "deviceLog": [
                        {"t": ts(59), "text": "Internetverbindung wurde erfolgreich hergestellt. IP-Adresse: 203.0.113.17", "kind": "good", "src": "Fritzbox-Protokoll"},
                        {"t": ts(60), "text": "Internetverbindung wurde getrennt.", "kind": "bad", "src": "Fritzbox-Protokoll"},
                        {"t": ts(61), "text": "DSL antwortet nicht (Keine DSL-Synchronisation).", "kind": "bad", "src": "Fritzbox-Protokoll"},
                        {"t": ts(300), "text": "WLAN-Gerät hat sich abgemeldet (5 GHz), Jos-Laptop, IP 192.168.178.23.", "kind": "info", "src": "Fritzbox-Protokoll"},
                        {"t": ts(1440), "text": "Zwangstrennung durch den Anbieter.", "kind": "bad", "src": "Fritzbox-Protokoll"},
                    ],
                    "deviceLogError": "",
                    "events": list(self.events),
                }
                self.latest["self"] = self.latest["devices"][0]
                self.latest["access"] = {"found": True, "connected": True, "ip": "192.168.178.23", "device": "Jos-Laptop",
                                         "name": "Repeater Wohnzimmer", "model": "FRITZ!Repeater 1200 AX", "role": "repeater",
                                         "conn": "WLAN", "band": "5 GHz", "ssid": "FRITZ!Box 7590 AX", "channel": 44,
                                         "dbm": -48 - int(p["signal"] / 10), "rate": p["speed"], "uplink": "LAN", "uplinkBand": ""}
                self.latest["meshAps"] = [{"name": self.model, "model": self.model, "role": "box", "clients": 4},
                                          {"name": "Repeater Wohnzimmer", "model": "FRITZ!Repeater 1200 AX", "role": "repeater", "clients": 3}]
            self.stop.wait(self.interval)


# ---------------------------------------------------------------------------
# Eigenes Heimnetz-Zertifikat für https (nur Python-Standardbibliothek)
# ---------------------------------------------------------------------------
# Die Web-App läuft über https. iPhone/Safari erlauben ihr nur https-Verbindungen
# zum Rechner. Darum erzeugt das Programm beim ersten Start eine kleine eigene
# Zertifizierungsstelle („CheckMySpeed Heimnetz“), die nur für Adressen im
# Heimnetz (192.168.x.x, 10.x.x.x, 172.16–31.x.x, 127.x.x.x, localhost) gilt,
# und damit ein Zertifikat für die IP dieses Rechners.

CERT_DIR = os.path.join(HERE, "zertifikat")
CA_KEY = os.path.join(CERT_DIR, "heimnetz-ca.key")
CA_CRT = os.path.join(CERT_DIR, "heimnetz-ca.crt")
SRV_KEY = os.path.join(CERT_DIR, "server.key")
SRV_CRT = os.path.join(CERT_DIR, "server.crt")
CA_NAME = "CheckMySpeed Heimnetz"


def _der_len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, content):
    return bytes([tag]) + _der_len(len(content)) + content


def _seq(*items):
    return _tlv(0x30, b"".join(items))


def _int_der(v):
    b = v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big")
    return _tlv(0x02, b)


def _oid(s):
    parts = [int(x) for x in s.split(".")]
    out = bytes([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        enc = [p & 0x7F]
        p >>= 7
        while p:
            enc.append(0x80 | (p & 0x7F))
            p >>= 7
        out += bytes(reversed(enc))
    return _tlv(0x06, out)


def _bitstr(b):
    return _tlv(0x03, b"\x00" + b)


def _octets(b):
    return _tlv(0x04, b)


def _utf8(s):
    return _tlv(0x0C, s.encode("utf-8"))


def _time(dt):
    if dt.year < 2050:
        return _tlv(0x17, dt.strftime("%y%m%d%H%M%SZ").encode())
    return _tlv(0x18, dt.strftime("%Y%m%d%H%M%SZ").encode())


def _is_probable_prime(n, rounds=40):
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47, 53, 59, 61, 67, 71):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits):
    while True:
        c = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _is_probable_prime(c):
            return c


def rsa_new(bits=2048):
    e = 65537
    while True:
        p, q = _prime(bits // 2), _prime(bits // 2)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        if math.gcd(e, phi) != 1:
            continue
        n = p * q
        if n.bit_length() != bits:
            continue
        d = pow(e, -1, phi)
        return {"n": n, "e": e, "d": d, "p": p, "q": q}


def _key_der(k):
    p, q, d = k["p"], k["q"], k["d"]
    return _seq(_int_der(0), _int_der(k["n"]), _int_der(k["e"]), _int_der(d), _int_der(p), _int_der(q),
                _int_der(d % (p - 1)), _int_der(d % (q - 1)), _int_der(pow(q, -1, p)))


def _pem(label, der):
    b = base64.b64encode(der).decode()
    return "-----BEGIN %s-----\n%s\n-----END %s-----\n" % (label, "\n".join(b[i:i + 64] for i in range(0, len(b), 64)), label)


def _unpem(text):
    return base64.b64decode("".join(l for l in text.strip().splitlines() if not l.startswith("-----")))


def _der_read(b, i=0):
    """Liest ein DER-Element: (tag, inhalt, nächste Position)."""
    tag = b[i]
    ln = b[i + 1]
    j = i + 2
    if ln & 0x80:
        k = ln & 0x7F
        ln = int.from_bytes(b[j:j + k], "big")
        j += k
    return tag, b[j:j + ln], j + ln


def _key_from_der(der):
    _t, body, _ = _der_read(der)
    vals, i = [], 0
    while i < len(body):
        _t, c, i = _der_read(body, i)
        vals.append(int.from_bytes(c, "big"))
    return {"n": vals[1], "e": vals[2], "d": vals[3], "p": vals[4], "q": vals[5]}


def _spki(k):
    pub = _seq(_int_der(k["n"]), _int_der(k["e"]))
    return _seq(_seq(_oid("1.2.840.113549.1.1.1"), b"\x05\x00"), _bitstr(pub))


def _sign(k, data):
    digest_info = _seq(_seq(_oid("2.16.840.1.101.3.4.2.1"), b"\x05\x00"), _octets(hashlib.sha256(data).digest()))
    size = (k["n"].bit_length() + 7) // 8
    em = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    m = int.from_bytes(em, "big")
    p, q, d = k["p"], k["q"], k["d"]  # schneller über den chinesischen Restsatz
    m1, m2 = pow(m, d % (p - 1), p), pow(m, d % (q - 1), q)
    h = (pow(q, -1, p) * (m1 - m2)) % p
    return (m2 + h * q).to_bytes(size, "big")


def _name(cn):
    return _seq(_tlv(0x31, _seq(_oid("2.5.4.3"), _utf8(cn))), _tlv(0x31, _seq(_oid("2.5.4.10"), _utf8(CA_NAME))))


def _ext(oid, value, critical=False):
    return _seq(_oid(oid), *( [_tlv(0x01, b"\xff")] if critical else []), _octets(value))


def _key_id(k):
    return hashlib.sha1(_seq(_int_der(k["n"]), _int_der(k["e"]))).digest()


def _cert(subject_cn, subject_key, issuer_cn, issuer_key, days, exts):
    now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1)
    alg = _seq(_oid("1.2.840.113549.1.1.11"), b"\x05\x00")
    tbs = _seq(
        _tlv(0xA0, _int_der(2)),
        _int_der(secrets.randbits(63) | (1 << 62)),
        alg,
        _name(issuer_cn),
        _seq(_time(now), _time(now + timedelta(days=days))),
        _name(subject_cn),
        _spki(subject_key),
        _tlv(0xA3, _seq(*exts)),
    )
    return _seq(tbs, alg, _bitstr(_sign(issuer_key, tbs)))


PRIVATE_NETS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16"]


def make_ca():
    k = rsa_new(2048)
    # Gilt nur für Heimnetz-Adressen (Name Constraints): für fremde Webseiten wertlos.
    subtrees = [_seq(_tlv(0x87, n.network_address.packed + n.netmask.packed))
                for n in map(ipaddress.ip_network, PRIVATE_NETS)]
    subtrees.append(_seq(_tlv(0x82, b"localhost")))
    exts = [
        _ext("2.5.29.19", _seq(_tlv(0x01, b"\xff"), _int_der(0)), True),          # CA, keine Unter-CAs
        _ext("2.5.29.15", _tlv(0x03, b"\x01\x06"), True),                          # keyCertSign, cRLSign
        _ext("2.5.29.14", _octets(_key_id(k))),
        _ext("2.5.29.30", _seq(_tlv(0xA0, b"".join(subtrees))), True),             # nameConstraints
    ]
    der = _cert(CA_NAME, k, CA_NAME, k, 3650, exts)
    return k, der


def make_server_cert(ca_key, ips):
    k = rsa_new(2048)
    alt = [_tlv(0x82, b"localhost")] + [_tlv(0x87, ipaddress.ip_address(ip).packed) for ip in ips]
    exts = [
        _ext("2.5.29.19", _seq(), True),                                           # keine CA
        _ext("2.5.29.15", _tlv(0x03, b"\x05\xa0"), True),                          # digitalSignature, keyEncipherment
        _ext("2.5.29.37", _seq(_oid("1.3.6.1.5.5.7.3.1"))),                        # serverAuth
        _ext("2.5.29.17", _seq(*alt)),                                             # subjectAltName
        _ext("2.5.29.14", _octets(_key_id(k))),
        _ext("2.5.29.35", _seq(_tlv(0x80, _key_id(ca_key)))),
    ]
    der = _cert("CheckMySpeed Fritzbox-Programm", k, CA_NAME, ca_key, 800, exts)  # Apple: höchstens 825 Tage
    return k, der


def _write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _cert_info(der):
    """Ablaufdatum und IP-Adressen (subjectAltName) eines Zertifikats."""
    _t, cert, _ = _der_read(der)
    _t, tbs, _ = _der_read(cert)
    items, i = [], 0
    while i < len(tbs):
        t, c, i = _der_read(tbs, i)
        items.append((t, c))
    validity = next(c for t, c in items[3:6] if t == 0x30 and c[:1] in (b"\x17", b"\x18"))
    _t, _nb, j = _der_read(validity)
    t2, na, _ = _der_read(validity, j)
    end = datetime.strptime(na.decode(), "%y%m%d%H%M%SZ" if t2 == 0x17 else "%Y%m%d%H%M%SZ")
    ips = set()
    ext = next((c for t, c in items if t == 0xA3), b"")
    if ext:
        _t, exts, _ = _der_read(ext)
        i = 0
        while i < len(exts):
            _t, e, i = _der_read(exts, i)
            _t, oid, j = _der_read(e)
            if oid == _oid("2.5.29.17")[2:]:
                t, val, j = _der_read(e, j)
                if t == 0x01:
                    t, val, j = _der_read(e, j)
                _t, names, _ = _der_read(val)
                k = 0
                while k < len(names):
                    t, v, k = _der_read(names, k)
                    if t == 0x87:
                        ips.add(str(ipaddress.ip_address(v)))
    return end, ips


def ensure_certs(ips):
    """Legt Heimnetz-CA und Server-Zertifikat an bzw. erneuert sie bei neuer IP. Liefert True bei Erfolg."""
    nets = [ipaddress.ip_network(n) for n in PRIVATE_NETS]
    def private(ip):
        try:
            return any(ipaddress.ip_address(ip) in n for n in nets)
        except ValueError:
            return False
    ips = sorted({ip for ip in ips if ip and private(ip)} | {"127.0.0.1"})
    os.makedirs(CERT_DIR, exist_ok=True)
    try:
        if os.path.exists(CA_KEY) and os.path.exists(CA_CRT):
            with open(CA_KEY) as f:
                ca_key = _key_from_der(_unpem(f.read()))
        else:
            print("  Erzeuge einmalig das Heimnetz-Zertifikat (dauert ein paar Sekunden) …")
            ca_key, ca_der = make_ca()
            _write_private(CA_KEY, _pem("RSA PRIVATE KEY", _key_der(ca_key)))
            with open(CA_CRT, "w") as f:
                f.write(_pem("CERTIFICATE", ca_der))
            for p in (SRV_KEY, SRV_CRT):
                if os.path.exists(p):
                    os.remove(p)
        renew = True
        if os.path.exists(SRV_KEY) and os.path.exists(SRV_CRT):
            with open(SRV_CRT) as f:
                end, have = _cert_info(_unpem(f.read()))
            renew = not set(ips) <= have or end - datetime.now(timezone.utc).replace(tzinfo=None) < timedelta(days=30)
        if renew:
            k, der = make_server_cert(ca_key, ips)
            _write_private(SRV_KEY, _pem("RSA PRIVATE KEY", _key_der(k)))
            with open(SRV_CRT, "w") as f:
                f.write(_pem("CERTIFICATE", der))
        return True
    except Exception as e:
        print("  Zertifikat konnte nicht erstellt werden: %s" % e)
        return False


def ca_der():
    with open(CA_CRT) as f:
        return _unpem(f.read())


def ca_mobileconfig():
    """Profil zum Installieren auf iPhone/iPad (Safari lädt es direkt)."""
    der = ca_der()
    fp = hashlib.sha256(der).hexdigest()
    pl = {
        "PayloadType": "Configuration", "PayloadVersion": 1,
        "PayloadIdentifier": "de.checkmyspeed.heimnetz." + fp[:12],
        "PayloadUUID": str(uuid.UUID(fp[:32])),
        "PayloadDisplayName": "CheckMySpeed Heimnetz",
        "PayloadDescription": "Erlaubt der CheckMySpeed-Web-App die sichere Verbindung zum Fritzbox-Programm auf deinem Rechner. Gilt nur für Adressen im Heimnetz.",
        "PayloadOrganization": "CheckMySpeed",
        "PayloadContent": [{
            "PayloadType": "com.apple.security.root", "PayloadVersion": 1,
            "PayloadIdentifier": "de.checkmyspeed.heimnetz.ca." + fp[:12],
            "PayloadUUID": str(uuid.UUID(fp[32:64])),
            "PayloadDisplayName": CA_NAME,
            "PayloadContent": der,
        }],
    }
    return plistlib.dumps(pl)


def ca_fingerprint():
    h = hashlib.sha256(ca_der()).hexdigest().upper()
    return " ".join(h[i:i + 2] for i in range(0, len(h), 2))


class TLSServer(ThreadingHTTPServer):
    """Wie ThreadingHTTPServer, aber der TLS-Handshake läuft im Thread der Anfrage."""
    def __init__(self, addr, handler, ctx):
        super().__init__(addr, handler)
        self.ctx = ctx

    def finish_request(self, request, client_address):
        try:
            request.settimeout(15)
            request = self.ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return  # z. B. Zertifikat (noch) nicht vertraut: Browser bricht ab
        try:
            self.RequestHandlerClass(request, client_address, self)
        finally:
            try:
                request.close()
            except OSError:
                pass

    def shutdown_request(self, request):
        try:
            request.close()
        except OSError:
            pass


def start_https(collector, port, lan):
    ips = ["127.0.0.1"] + ([lan_ip()] if lan else [])
    if not ensure_certs(ips):
        return None, None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(SRV_CRT, SRV_KEY)
    for p in range(port, port + 20):
        try:
            srv = TLSServer(("0.0.0.0" if lan else "127.0.0.1", p), make_handler(collector, https=True), ctx)
        except OSError:
            continue
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, p
    return None, None


# ---------------------------------------------------------------------------
# Lokaler Webserver
# ---------------------------------------------------------------------------
# Seiten, die die Fritzbox-Daten abrufen dürfen (zusätzlich zur eigenen Adresse):
# die veröffentlichte Web-App, die Datei per Doppelklick (Origin „null“) und localhost.
ALLOWED_ORIGINS = {"https://josontag-git.github.io", "null"}
LOCAL_ORIGIN = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$")


def try_login(host, user, password):
    """Prüft die Zugangsdaten. Liefert (box, None) oder (None, (code, text))."""
    host = (host or "fritz.box").strip()
    if not re.match(r"^[A-Za-z0-9.\-:\[\]]{1,253}$", host):
        return None, ("input", "Ungültige Adresse der Fritzbox.")
    box = TR064(host, user or "", password or "")
    try:
        box.model = box.discover()
        box.call("DeviceInfo:1", "GetInfo")
        return box, None
    except AuthError:
        return None, ("auth", "Benutzername oder Kennwort falsch, oder dem Benutzer fehlt das Recht „FRITZ!Box Einstellungen“.")
    except Unreachable as e:
        return None, ("unreachable", "Fritzbox unter „%s“ nicht erreichbar (%s). In der Fritzbox unter Heimnetz → Netzwerk → "
                                     "Netzwerkeinstellungen muss „Zugriff für Anwendungen zulassen“ an sein." % (host, e))
    except Exception as e:
        return None, ("error", "Fehler bei der Anmeldung: %s" % e)


# ---------------------------------------------------------------------------
# Versand an die Datenbank der Web-App (Firebase Realtime Database)
# ---------------------------------------------------------------------------
# Fest hinterlegt, damit keine fremde Seite die Daten woandershin umleiten kann.
FIREBASE_HOST = "check-my-speed-default-rtdb.europe-west1.firebasedatabase.app"
FIREBASE_KEY = "AIzaSyDNYvp67mdlsSFeugYOJGWXmjzxup7UH6c"  # benennt nur das Projekt, kein Geheimnis
FIREBASE_REFERER = "https://josontag-git.github.io/"
FIREBASE_TOKEN_URL = "https://securetoken.googleapis.com/v1/token?key=" + FIREBASE_KEY
FIREBASE_NODE = "https://" + FIREBASE_HOST + "/app/d/fritz-box.json?auth="
IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
IPV6 = re.compile(r"(?<![\w:])(?:[0-9a-fA-F]{1,4}:){2,}(?::?[0-9a-fA-F]{0,4}){1,6}")
CLOCK = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")
MACADDR = re.compile(r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b")


def _no_addresses(text):
    text = MACADDR.sub("…", IPV4.sub("…", text or ""))
    return IPV6.sub(lambda m: m.group(0) if CLOCK.match(m.group(0)) else "…", text)[:200]


def cloud_payload(collector):
    """Auszug für die Web-App, ohne Kennwort, IP- und MAC-Adressen. None = noch nichts zu melden."""
    with collector.data_lock:
        d = dict(collector.latest)
        events = list(collector.events)
    if d.get("loading") or d.get("needLogin") or not d.get("t"):
        return None
    out = {"v": VERSION, "model": (d.get("device") or {}).get("model") or d.get("model") or ""}
    ev = sorted(events + list(d.get("deviceLog") or []), key=lambda e: -e["t"])[:40]
    out["events"] = [{"t": e["t"], "text": _no_addresses(e["text"]), "kind": e["kind"], "src": e["src"]} for e in ev]
    if not d.get("ok"):
        out["error"] = _no_addresses(d.get("error") or "Fritzbox nicht erreichbar")
        return out
    out["ok"] = True
    c, l, x = d.get("connection"), d.get("link") or {}, d.get("dsl")
    out["connection"] = {k: c.get(k) for k in ("status", "uptime")} if c else None
    out["link"] = {k: l.get(k) for k in ("accessType", "maxDown", "maxUp", "rateDown", "rateUp")}
    out["dsl"] = {k: x.get(k) for k in ("down", "up", "snrDown")} if x else None
    out["wlan"] = [{k: n.get(k) for k in ("index", "ssid", "enabled", "channel", "standard", "band", "devices")} for n in d.get("wlan") or []]
    out["meshError"] = d.get("meshError")
    devs = mesh_devices(collector.mesh)
    for w in d.get("devices") or []:  # ohne Mesh-Übersicht: wenigstens die Geräte direkt an der Fritzbox
        k = dev_id(w.get("mac"))
        if k and k not in devs and collector.mesh is None:
            devs[k] = {"device": w.get("name") or "", "name": out["model"] or "Fritzbox", "role": "box", "conn": "WLAN",
                       "band": w.get("band"), "rate": w.get("speed"), "fallback": True}
    keep = ("device", "name", "model", "role", "conn", "band", "channel", "dbm", "rate", "port", "uplink", "uplinkBand", "fallback")
    out["dev"] = {k: {f: a[f] for f in keep if a.get(f) not in (None, "")} for k, a in devs.items()}
    return out


class CloudPush:
    """Schickt den Stand der Fritzbox an die Datenbank: sofort bei Wechseln, sonst alle 30 Sekunden."""
    EVERY = 30

    def __init__(self, collector):
        self.collector = collector
        self.lock = threading.Lock()
        c = _read_store().get("cloud") or {}
        self.uid, self.rt = str(c.get("uid") or ""), str(c.get("rt") or "")
        self.token, self.token_end = "", 0
        self.sent, self.sent_key, self.last_ok, self.error = 0, None, 0, ""
        self.ctx = ssl.create_default_context()
        if not self.ctx.get_ca_certs() and os.path.exists("/etc/ssl/cert.pem"):
            self.ctx.load_verify_locations("/etc/ssl/cert.pem")  # Python von python.org bringt auf dem Mac keine Zertifikate mit

    def status(self):
        return {"on": bool(self.rt), "ok": self.last_ok, "error": self.error}

    def _http(self, url, data, ctype, method):
        req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": ctype, "Referer": FIREBASE_REFERER})
        with urllib.request.urlopen(req, timeout=15, context=self.ctx if url.startswith("https") else None) as r:
            return json.loads(r.read() or b"null")

    def _token(self, rt):
        d = self._http(FIREBASE_TOKEN_URL, urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": rt}).encode(),
                       "application/x-www-form-urlencoded", "POST")
        return d["id_token"], time.time() + int(d["expires_in"]) - 120, str(d.get("user_id") or "")

    def _put(self, body):
        self._http(FIREBASE_NODE + urllib.parse.quote(self.token), json.dumps(dict(body, o=self.uid, t={".sv": "timestamp"})).encode("utf-8"),
                   "application/json", "PUT")

    def pair(self, rt, save):
        """Verknüpft das Programm mit der Google-Anmeldung des Admins. Liefert eine Fehlermeldung oder ""."""
        with self.lock:
            try:
                token, end, uid = self._token(rt)
            except urllib.error.HTTPError:
                return "Firebase nimmt die Anmeldung nicht an. Bitte in der Web-App ab- und neu anmelden."
            except (OSError, ValueError, KeyError, TypeError) as e:
                return "Firebase ist vom Programm aus nicht erreichbar (%s)." % getattr(e, "reason", e)
            if not uid:
                return "Firebase hat keinen Benutzer gemeldet."
            if self.rt and self.uid != uid:
                return "Das Programm ist schon mit einem anderen Benutzer verknüpft. Dieser muss sich zuerst dort abmelden."
            self.uid, self.rt, self.token, self.token_end = uid, rt, token, end
            self.sent, self.sent_key, self.error = 0, None, ""
            store = _read_store()
            store.pop("cloud", None)
            if save:
                store["cloud"] = {"uid": uid, "rt": rt}
            _write_store(store)
        return ""

    def unpair(self):
        with self.lock:
            if self.rt:
                try:
                    if time.time() > self.token_end:
                        self.token, self.token_end, _ = self._token(self.rt)
                    self._put({"off": True})
                except (OSError, ValueError, KeyError, TypeError):
                    pass  # ohne Verbindung veraltet der letzte Stand in der App von selbst
            self.uid = self.rt = self.token = ""
            self.token_end = self.last_ok = 0
            self.error = ""

    def step(self):
        with self.lock:
            if not self.rt:
                return
            body = cloud_payload(self.collector)
            if body is None:
                return
            key = json.dumps([body.get("ok"), body.get("error"), (body.get("connection") or {}).get("status"),
                              sorted((k, a.get("name"), a.get("conn"), a.get("band")) for k, a in (body.get("dev") or {}).items())], default=str)
            if key == self.sent_key and time.time() - self.sent < self.EVERY:
                return
            self.sent = time.time()
            try:
                if time.time() > self.token_end:
                    self.token, self.token_end, _ = self._token(self.rt)
                self._put(body)
                self.sent_key, self.last_ok, self.error = key, int(time.time() * 1000), ""
            except urllib.error.HTTPError as e:
                self.token_end = 0
                self.sent_key = key
                self.error = "Firebase lehnt die Daten ab (HTTP %s). Bitte in den Einstellungen der Web-App neu verbinden." % e.code
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.sent_key = key
                self.error = "Firebase nicht erreichbar: %s" % getattr(e, "reason", e)

    def run(self):
        while not self.collector.stop.wait(2):
            try:
                self.step()
            except Exception as e:  # nie abstürzen
                self.error = "Senden fehlgeschlagen: %s" % e


HTTPS_PORT = None  # wird beim Start gesetzt
HTTP_PORT = None
CLOUD = None  # wird beim Start gesetzt


def _read_store():
    try:
        with open(LOGIN_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_store(d):
    if d:
        _write_private(LOGIN_FILE, json.dumps(d, ensure_ascii=False))
    else:
        forget_login()


def save_login(host, user, password):
    _write_store(dict(_read_store(), host=host, user=user, password=password))


def load_login():
    d = _read_store()
    return (str(d.get("host") or "fritz.box"), str(d.get("user") or ""), str(d["password"])) if d.get("password") else None


def forget_login():
    try:
        os.remove(LOGIN_FILE)
    except OSError:
        pass


def _iphone_page(host_hdr):
    host = (host_hdr or "").rsplit(":", 1)[0] or "IP-DIESES-RECHNERS"
    https_url = "https://%s:%s" % (host, HTTPS_PORT) if HTTPS_PORT else ""
    http_url = "http://%s:%s" % (host, HTTP_PORT)
    fp = ""
    try:
        fp = ca_fingerprint()
    except Exception:
        pass
    return ("""<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>iPhone einrichten</title>
<style>
body{margin:0;background:#000;color:#f3f5f6;font:16px/1.5 -apple-system,system-ui,sans-serif}
main{max-width:560px;margin:0 auto;padding:24px 18px 48px}h1{font-size:26px;margin:0 0 6px}
p{color:#c9d0d4}ol{padding-left:22px}li{margin:0 0 14px}b{color:#fff}
.card{background:#0a0c0e;border:1px solid #1a1f23;border-radius:18px;padding:16px 18px;margin:16px 0}
a.btn{display:block;text-align:center;background:#e9f0f3;color:#000;font-weight:700;border-radius:12px;padding:14px;text-decoration:none;margin:10px 0}
code{background:#15191c;border-radius:6px;padding:2px 6px;overflow-wrap:anywhere}.ok{color:#7ee081}.bad{color:#ff6b6b}
small{color:#8b979e;overflow-wrap:anywhere}
</style></head><body><main>
<h1>iPhone für die Web-App einrichten</h1>
<p>Die CheckMySpeed-Web-App läuft über https. Damit sie die Fritzbox-Daten von diesem Rechner holen darf, braucht das iPhone
<b>einmalig</b> das Heimnetz-Zertifikat dieses Programms. Es gilt nur für Adressen in deinem Heimnetz.</p>
<div class="card"><ol>
<li><b>Profil laden:</b> Diese Seite in <b>Safari</b> öffnen und tippen:
<a class="btn" href="/zertifikat.mobileconfig">Profil laden</a> Bei „Konfigurationsprofil laden?“ auf <b>Zulassen</b> tippen.</li>
<li><b>Installieren:</b> <b>Einstellungen</b> öffnen, oben auf <b>Profil geladen</b> tippen (oder Allgemein → VPN und Geräteverwaltung),
dann <b>Installieren</b>, Code eingeben, nochmals <b>Installieren</b>.</li>
<li><b>Vertrauen einschalten:</b> Einstellungen → Allgemein → Info → ganz unten <b>Zertifikatsvertrauenseinstellungen</b> →
<b>CheckMySpeed Heimnetz</b> einschalten → Fortfahren.</li>
<li><b>Prüfen:</b> <span id="chk">Tippe auf „Verbindung prüfen“.</span>
<a class="btn" href="#" id="test">Verbindung prüfen</a></li>
<li><b>Fertig:</b> In der Web-App unter Einstellungen → „Fritzbox“ die Adresse
<code>%(hostport)s</code> eintragen. Die Verbindung läuft sicher über <code>%(https)s</code>.</li>
</ol></div>
<p><small>Fingerabdruck (SHA-256) des Zertifikats, zum Vergleich mit dem Programmfenster:<br>%(fp)s</small></p>
<p><small>Ändert sich die IP-Adresse des Rechners, erneuert das Programm sein Zertifikat beim nächsten Start selbst. Das Profil auf dem iPhone bleibt gültig.</small></p>
</main><script>
document.getElementById('test').onclick=async function(e){e.preventDefault();var c=document.getElementById('chk');c.textContent='Prüfe …';c.className='';
try{var r=await fetch('%(https)s/api/fritz/ping',{cache:'no-store'});if(!r.ok)throw 0;c.textContent='Klappt! Die sichere Verbindung steht.';c.className='ok';}
catch(_){c.textContent='Noch keine sichere Verbindung. Schritte 1 bis 3 prüfen, vor allem das Einschalten in Schritt 3.';c.className='bad';}};
</script></body></html>""" % {"hostport": "%s:%s" % (host, HTTP_PORT), "https": https_url, "fp": fp}).encode("utf-8")


def make_handler(collector, https=False):
    class Handler(BaseHTTPRequestHandler):
        server_version = "FritzMonitor/" + VERSION

        def log_message(self, fmt, *args):
            pass  # Konsole ruhig halten

        def _origin_ok(self):
            origin = self.headers.get("Origin")
            if origin is None:
                return True  # gleiche Seite (GET) oder kein Browser
            host = self.headers.get("Host", "").rsplit(":", 1)[0]
            m = re.match(r"^https?://([^/:]+|\[[^\]]+\])(:\d+)?$", origin)
            # eigene Adresse (auch die http-/https-Schwester auf dem anderen Port)
            return origin in ALLOWED_ORIGINS or bool(LOCAL_ORIGIN.match(origin)) or bool(m and host and m.group(1) == host)

        def _cors(self):
            origin = self.headers.get("Origin")
            if origin and self._origin_ok():
                return {"Access-Control-Allow-Origin": origin, "Vary": "Origin",
                        "Access-Control-Allow-Private-Network": "true"}
            return {}

        def _send(self, code, body, ctype, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in dict(self._cors(), **(extra or {})).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_OPTIONS(self):
            if not self._origin_ok():
                return self._send(403, b"", "text/plain")
            self._send(204, b"", "text/plain", {
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
                "Access-Control-Max-Age": "600",
            })

        def do_POST(self):
            path = self.path.partition("?")[0]
            if not self._origin_ok():
                return self._json(403, {"ok": False, "code": "origin", "error": "Diese Seite darf die Fritzbox nicht steuern."})
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 10000)
                body = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, TypeError):
                body = {}
            if path == "/api/fritz/login":
                if not collector.login_lock.acquire(blocking=False):
                    return self._json(409, {"ok": False, "code": "busy", "error": "Anmeldung läuft bereits."})
                try:
                    if isinstance(collector, DemoCollector):
                        return self._json(200, {"ok": True, "model": collector.model, "demo": True})
                    box, err = try_login(str(body.get("host") or ""), str(body.get("user") or ""), str(body.get("password") or ""))
                    if err:
                        print("  [%s] Anmeldung fehlgeschlagen: %s" % (datetime.now().strftime("%H:%M:%S"), err[1]))
                        return self._json(200, {"ok": False, "code": err[0], "error": err[1]})
                    collector.set_box(box)
                    saved = False
                    if body.get("save") is True:
                        try:
                            save_login(box.host, box.user, str(body.get("password") or ""))
                            saved = True
                        except OSError as e:
                            print("  Zugangsdaten konnten nicht gespeichert werden: %s" % e)
                    else:
                        forget_login()
                    # Schickt die Web-App ihre Google-Anmeldung mit, sendet das Programm die Daten an die Datenbank
                    cloud = CLOUD.pair(str(body["cloud"]), saved) if CLOUD and body.get("cloud") else None
                    return self._json(200, {"ok": True, "model": box.model, "host": box.host, "user": box.user,
                                            "saved": saved, "cloudError": cloud, "cloud": CLOUD.status() if CLOUD else None})
                finally:
                    collector.login_lock.release()
            if path == "/api/fritz/logout":
                if CLOUD:
                    CLOUD.unpair()
                collector.clear_box()
                forget_login()
                return self._json(200, {"ok": True})
            self._send(404, b"Nicht gefunden", "text/plain; charset=utf-8")

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path in ("/", "/index.html", "/netz-monitor.html"):
                try:
                    with open(HTML_FILE, "rb") as f:
                        body = f.read()
                except OSError:
                    body = "netz-monitor.html fehlt im Ordner des Skripts.".encode("utf-8")
                    return self._send(404, body, "text/plain; charset=utf-8")
                return self._send(200, body, "text/html; charset=utf-8")
            if path == "/api/fritz/ping":
                return self._json(200, {"bridge": True, "version": VERSION, "loggedIn": collector.box is not None,
                                        "httpsPort": HTTPS_PORT, "https": https})
            if path in ("/iphone", "/iphone/", "/einrichten"):
                return self._send(200, _iphone_page(self.headers.get("Host")), "text/html; charset=utf-8")
            if path == "/zertifikat.mobileconfig":
                try:
                    return self._send(200, ca_mobileconfig(), "application/x-apple-aspen-config",
                                      {"Content-Disposition": 'attachment; filename="CheckMySpeed-Heimnetz.mobileconfig"'})
                except OSError:
                    return self._send(404, "Kein Zertifikat vorhanden.".encode("utf-8"), "text/plain; charset=utf-8")
            if path == "/heimnetz-ca.crt":
                try:
                    return self._send(200, ca_der(), "application/x-x509-ca-cert",
                                      {"Content-Disposition": 'attachment; filename="CheckMySpeed-Heimnetz.crt"'})
                except OSError:
                    return self._send(404, "Kein Zertifikat vorhanden.".encode("utf-8"), "text/plain; charset=utf-8")
            if path == "/api/fritz":
                if not self._origin_ok():
                    return self._json(403, {"ok": False, "error": "Nicht erlaubt"})
                since = 0
                m = re.search(r"since=(\d+)", query)
                if m:
                    since = int(m.group(1))
                body = json.dumps(collector.snapshot(since, self.client_address[0]), ensure_ascii=False).encode("utf-8")
                return self._send(200, body, "application/json; charset=utf-8")
            if path in ("/fritz-verlauf.csv", "/fritz-ereignisse.csv"):
                if not self._origin_ok():
                    return self._send(403, b"", "text/plain")
                fn = HISTORY_CSV if "verlauf" in path else EVENTS_CSV
                try:
                    with open(fn, "rb") as f:
                        body = f.read()
                except OSError:
                    body = b""
                return self._send(200, body, "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="%s"' % os.path.basename(fn)})
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            self._send(404, b"Nicht gefunden", "text/plain; charset=utf-8")

    return Handler


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.178.1", 9))  # kein Paket, nur Routenwahl
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ""


def start_server(collector, port, lan=False):
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("0.0.0.0" if lan else "127.0.0.1", p), make_handler(collector))
            srv.daemon_threads = True
            return srv, p
        except OSError:
            continue
    raise SystemExit("Kein freier Port zwischen %d und %d gefunden." % (port, port + 19))


# ---------------------------------------------------------------------------
# Anmeldung
# ---------------------------------------------------------------------------
def ask(prompt, default=""):
    try:
        v = input("%s%s: " % (prompt, " [%s]" % default if default else "")).strip()
    except EOFError:
        v = ""
    return v or default


def auto_login(args):
    """Nur wenn Kennwort per Umgebungsvariable FRITZ_PASSWORD gesetzt ist (z. B. für Autostart)."""
    password = os.environ.get("FRITZ_PASSWORD") or ""
    if not password:
        return None
    host = args.host or os.environ.get("FRITZ_HOST") or "fritz.box"
    user = args.user or os.environ.get("FRITZ_USER") or ""
    box, err = try_login(host, user, password)
    if err:
        print("  Automatische Anmeldung fehlgeschlagen: %s" % err[1])
        print("  Bitte im Browser unter Einstellungen → „Fritzbox“ anmelden.\n")
        return None
    return box


def main():
    ap = argparse.ArgumentParser(description="Fritzbox-Daten für CheckMySpeed")
    ap.add_argument("--host", help="Adresse der Fritzbox (Standard: fritz.box)")
    ap.add_argument("--user", help="Fritzbox-Benutzername")
    ap.add_argument("--port", type=int, default=8765, help="Port der lokalen Seite (Standard: 8765)")
    ap.add_argument("--interval", type=int, default=10, help="Abfrage alle N Sekunden (Standard: 10)")
    ap.add_argument("--demo", action="store_true", help="Beispieldaten ohne Fritzbox anzeigen")
    ap.add_argument("--no-browser", action="store_true", help="Browser nicht automatisch öffnen")
    ap.add_argument("--lan", action="store_true", help="Auch vom Handy im WLAN erreichbar machen (ohne Nachfrage)")
    ap.add_argument("--local", action="store_true", help="Nur auf diesem Rechner erreichbar (ohne Nachfrage)")
    ap.add_argument("--no-https", action="store_true", help="Keine sichere Verbindung (https) für die Web-App anbieten")
    ap.add_argument("--allow-origin", action="append", default=[], help="Weitere Web-Adresse, die die Daten abrufen darf")
    args = ap.parse_args()
    ALLOWED_ORIGINS.update(o.rstrip("/") for o in args.allow_origin)
    args.interval = max(5, min(3600, args.interval))

    print("Fritzbox-Monitor %s\n" % VERSION)
    if args.demo:
        collector = DemoCollector(args.interval)
    else:
        collector = Collector(None, args.interval)
        box = auto_login(args)
        if box:
            collector.set_box(box)
            print("  Automatisch angemeldet an %s.\n" % (box.model or box.host))
        elif load_login():
            # ohne Vorab-Prüfung: ist die Fritzbox gerade nicht erreichbar, versucht es die Abfrage weiter
            host, user, password = load_login()
            collector.set_box(TR064(host, user, password))
            print("  Melde mich mit den gemerkten Zugangsdaten an %s an.\n" % host)

    global CLOUD
    if not args.demo:
        CLOUD = CloudPush(collector)
        threading.Thread(target=CLOUD.run, daemon=True).start()
        if CLOUD.rt:
            print("  Die Daten gehen verschlüsselt an die Datenbank der Web-App.\n")

    lan = args.lan
    if not args.lan and not args.local:
        a = ask("Soll der Monitor auch vom Handy im WLAN erreichbar sein? (j/n)", "n")
        lan = a.lower().startswith(("j", "y"))
    threading.Thread(target=collector.run, daemon=True).start()
    srv, port = start_server(collector, args.port, lan)
    global HTTP_PORT, HTTPS_PORT
    HTTP_PORT = port
    hsrv, HTTPS_PORT = (None, None) if args.no_https else start_https(collector, port + 1, lan)
    url = "http://127.0.0.1:%d/" % port
    print("\n  Monitor läuft: %s" % url)
    if lan:
        ip = lan_ip()
        print("  Vom Handy (im selben WLAN) im Browser öffnen: http://%s:%d/" % (ip or "<IP dieses Rechners>", port))
        print("  Hinweis: Jedes Gerät in deinem WLAN kann diese Seite dann aufrufen.")
        if HTTPS_PORT:
            print("\n  Für die Web-App auf dem iPhone (einmalig): in Safari http://%s:%d/iphone öffnen" % (ip or "<IP>", port))
            print("  und das Zertifikat installieren. Danach verbindet sich die Web-App sicher über https://%s:%d" % (ip or "<IP>", HTTPS_PORT))
            try:
                print("  Fingerabdruck des Zertifikats: %s" % ca_fingerprint()[:47] + " …")
            except Exception:
                pass
    if collector.box is None:
        print("  Anmeldung an der Fritzbox: im Browser unter Einstellungen → „Fritzbox“ eintragen.")
    print("  Dieses Fenster offen lassen. Beenden mit Strg+C oder Fenster schließen.")
    print("  Verlauf wird gespeichert in: %s\n" % HERE)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")
    finally:
        collector.stop.set()
        srv.server_close()
        if hsrv:
            hsrv.server_close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nBeendet.")
