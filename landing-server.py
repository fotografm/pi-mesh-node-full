#!/usr/bin/env python3
"""
landing-server.py — raspi20
Serves landing.html and notes.html on port 80.
Handles:
  GET  /           -> landing.html
  GET  /notes.html -> notes.html
  GET  /textsize.js -> page size control (A- 100% A+)
  GET  /notes      -> plain text quick note
  POST /notes      -> save plain text quick note
  GET  /api/notes  -> JSON array of all Keep-style notes
  POST /api/notes  -> create a new note
  PUT  /api/notes/<id>    -> update a note
  DELETE /api/notes/<id>  -> delete a note
  POST /shutdown   -> system shutdown
  POST /reboot     -> system reboot

  API for the right-hand Radio + Services panes of the :8084 page (served by
  rns-web, so it calls these cross-origin; CORS headers on every /api reply).
  This process is the one that a radio change does NOT restart.
  GET  /api/services                 status of the services (+ running rnsd version)
  POST /api/service/<name>/<action>  start (= enable --now) | stop (= disable --now) | restart
  GET  /api/radio                    RNode settings in ~/.reticulum/config + what runs now
                                     (live state from /dev/shm/raspi20-rnode.json, written by rns-web)
  POST /api/radio                    new frequency / bandwidth / SF / CR -> backup + restart rnsd
  POST /api/radio/undo               the settings from before the last Apply (manual only)
  POST /api/clear-announces          empty rns-web's announce list + rns-map /reset
                                     (nodes, dots and its Live Announces feed)
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("landing")

HTTP_HOST  = "0.0.0.0"
HTTP_PORT  = 80
HOME       = Path.home()
SERVE_DIR  = HOME   # files served from ~/

NOTES_TXT  = HOME / "notes.txt"    # quick notepad
NOTES_JSON = HOME / "notes.json"   # Keep-style notes


# ── Notes helpers ─────────────────────────────────────────────────────────────

def load_notes() -> list:
    if NOTES_JSON.exists():
        try:
            return json.loads(NOTES_JSON.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []

def save_notes(notes: list):
    NOTES_JSON.write_text(
        json.dumps(notes, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

# ── HTTP helpers ──────────────────────────────────────────────────────────────

def resp(writer, status: str, ctype: str, body: bytes):
    header = (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode()
    writer.write(header + body)

def ok_html(writer, path: Path):
    try:
        body = path.read_bytes()
        resp(writer, "200 OK", "text/html; charset=utf-8", body)
    except FileNotFoundError:
        resp(writer, "404 Not Found", "text/plain", b"File not found")

def ok_json(writer, data):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    resp(writer, "200 OK", "application/json; charset=utf-8", body)

def ok_text(writer, text: str):
    resp(writer, "200 OK", "text/plain; charset=utf-8", text.encode("utf-8"))

def not_found(writer):
    resp(writer, "404 Not Found", "text/plain", b"Not found")

def get_body(raw: str) -> str:
    idx = raw.find("\r\n\r\n")
    return raw[idx + 4:] if idx >= 0 else ""


# ── Services + Radio API (right-hand panes of the :8084 page) ─────────────────

VENV_BIN = HOME / "rns-web-venv" / "bin"

# start = enable --now, stop = disable --now, restart = restart.
# rns-web serves the :8084 page itself and rnsd takes rns-web with it
# (PartOf), so those two only get Restart: a Stop would kill this page.
SERVICES = [
    {"name": "rnsd",    "label": "Reticulum rnsd (owns the RAK4631)",           "actions": ["restart"]},
    {"name": "rns-web", "label": "LXMF chat + this page (rns-web)",             "actions": ["restart"]},
    {"name": "rns-map", "label": "LoRa map (rns-map)",                          "actions": ["start", "stop", "restart"]},
    {"name": "sdr-ws",  "label": "SDR waterfall (sdr-ws)",                      "actions": ["start", "stop", "restart"]},
    {"name": "landing", "label": "Landing page + this API (port 80)",           "actions": []},
]
SVC_BY_NAME = {s["name"]: s for s in SERVICES}

RNS_CONFIG  = HOME / ".reticulum" / "config"
RADIO_BAK   = HOME / ".reticulum" / "radio-backups"     # one file per Apply
RADIO_KEEP  = 10
RADIO_IFACE = "RNode RPI"
RADIO_KEYS  = ("frequency", "bandwidth", "spreadingfactor", "codingrate")
RNODE_STATE = Path("/dev/shm/raspi20-rnode.json")
BAND_LO, BAND_HI = 869_400_000, 869_650_000   # 10 % duty sub-band
BANDWIDTHS = [7800, 10400, 15600, 20800, 31250, 41700, 62500, 125000, 250000, 500000]
SFS = range(7, 13)
CRS = range(5, 9)
PRESETS = [
    {"name": "NL / Munich", "frequency": 869463000, "bandwidth": 125000, "spreadingfactor": 8,  "codingrate": 5},
    {"name": "MUC 1",       "frequency": 869475000, "bandwidth": 125000, "spreadingfactor": 7,  "codingrate": 5},
    {"name": "Old 869.525", "frequency": 869525000, "bandwidth": 250000, "spreadingfactor": 10, "codingrate": 5},
]
radio_lock = asyncio.Lock()
_radio_changed_at = 0.0   # readings older than the last Apply/Undo are stale


def _run(cmd, timeout=5):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _svc_status(name):
    try:
        return _run(["systemctl", "is-active", name], 3).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


_rnsd_ver = {}
def _rnsd_version():
    """Version of the rnsd that runs now, from its own start-up log line."""
    try:
        pid = int(_run(["systemctl", "show", "-p", "MainPID", "--value", "rnsd"], 3).stdout.strip() or 0)
    except Exception:
        return None
    if pid <= 0:
        return None
    if pid not in _rnsd_ver:
        try:
            out = _run(["sudo", "-n", "journalctl", "_PID=%d" % pid, "-o", "cat", "--no-pager"], 8).stdout
        except Exception:
            return None
        m = re.search(r"Started rnsd version (\S+)", out)
        if not m:
            return None
        _rnsd_ver.clear()
        _rnsd_ver[pid] = m.group(1)
    return _rnsd_ver[pid]


def _get_rnode():
    """RNode state as last seen by rns-web's 1 s rnstatus poll (no rnstatus here)."""
    if _svc_status("rnsd") != "active":
        return {"rnsd": False, "up": None, "noise": None}
    try:
        st = json.loads(RNODE_STATE.read_text())
    except Exception:
        return {"rnsd": True, "up": None, "noise": None}
    ts = st.get("ts", 0)
    if time.time() - ts > 15 or ts < _radio_changed_at:   # rns-web stopped/starting, or from before the change
        return {"rnsd": True, "up": None, "noise": None}
    return {"rnsd": True, "up": st.get("up"), "noise": st.get("noise"), "bitrate": st.get("bitrate")}


def _bitrate(r):
    sf, cr, bw = r["spreadingfactor"], r["codingrate"], r["bandwidth"]
    return sf * ((4.0 / cr) / (2 ** sf / (bw / 1000))) * 1000


def _radio_section(lines):
    start = None
    for n, line in enumerate(lines):
        t = line.strip()
        if start is None:
            if t == "[[" + RADIO_IFACE + "]]":
                start = n + 1
        elif t.startswith("["):
            return start, n
    if start is None:
        raise ValueError("[[%s]] not found in %s" % (RADIO_IFACE, RNS_CONFIG))
    return start, len(lines)


def _read_radio(text=None):
    lines = (text if text is not None else RNS_CONFIG.read_text()).splitlines()
    a, b = _radio_section(lines)
    out = {}
    for line in lines[a:b]:
        m = re.match(r"\s*(\w+)\s*=\s*(\S+)", line)
        if m and m.group(1) in RADIO_KEYS:
            out[m.group(1)] = int(float(m.group(2)))
    missing = [k for k in RADIO_KEYS if k not in out]
    if missing:
        raise ValueError("missing in [[%s]]: %s" % (RADIO_IFACE, ", ".join(missing)))
    return out


def _check_radio(r):
    try:
        v = {k: int(r[k]) for k in RADIO_KEYS}
    except (KeyError, TypeError, ValueError):
        raise ValueError("frequency, bandwidth, spreadingfactor and codingrate are all needed")
    if v["bandwidth"] not in BANDWIDTHS:
        raise ValueError("bandwidth must be one of the RNode values")
    if v["spreadingfactor"] not in SFS:
        raise ValueError("SF must be 7 to 12")
    if v["codingrate"] not in CRS:
        raise ValueError("CR must be 5 to 8 (4/5 to 4/8)")
    if v["bandwidth"] > BAND_HI - BAND_LO:
        raise ValueError("%g kHz is wider than the 250 kHz band" % (v["bandwidth"] / 1000))
    lo = v["frequency"] - v["bandwidth"] / 2
    hi = v["frequency"] + v["bandwidth"] / 2
    if lo < BAND_LO or hi > BAND_HI:
        raise ValueError("%.4f to %.4f MHz is outside 869.400 to 869.650 MHz; at %g kHz the "
                         "centre must be %.4f to %.4f MHz" % (
                             lo / 1e6, hi / 1e6, v["bandwidth"] / 1000,
                             (BAND_LO + v["bandwidth"] / 2) / 1e6, (BAND_HI - v["bandwidth"] / 2) / 1e6))
    return v


def _write_radio(v, backup=True):
    """Back up the config (if asked), then change the four lines in place."""
    text = RNS_CONFIG.read_text()
    lines = text.splitlines(keepends=True)
    a, b = _radio_section([l.rstrip("\n") for l in lines])
    for n in range(a, b):
        m = re.match(r"(\s*)(\w+)(\s*=\s*)\S+(.*)", lines[n].rstrip("\n"))
        if m and m.group(2) in RADIO_KEYS:
            lines[n] = "%s%s%s%d%s\n" % (m.group(1), m.group(2), m.group(3), v[m.group(2)], m.group(4))
    new = "".join(lines)
    _read_radio(new)
    if backup:
        RADIO_BAK.mkdir(exist_ok=True)
        shutil.copy2(RNS_CONFIG, RADIO_BAK / ("config." + time.strftime("%Y%m%d-%H%M%S")))
        for old in sorted(RADIO_BAK.glob("config.*"))[:-RADIO_KEEP]:
            old.unlink()
    st = RNS_CONFIG.stat()
    tmp = RNS_CONFIG.with_name(".config.radio-tmp")
    tmp.write_text(new)
    os.chmod(tmp, st.st_mode & 0o7777)
    os.replace(tmp, RNS_CONFIG)


def _backups():
    return sorted(RADIO_BAK.glob("config.*")) if RADIO_BAK.is_dir() else []


def _post_local(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=b"", method="POST"), timeout=5) as r:
            return True, json.loads(r.read() or b"{}")
    except Exception as e:
        return False, str(e)


def api_resp(writer, data, status="200 OK"):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    writer.write((
        f"HTTP/1.1 {status}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Access-Control-Allow-Origin: *\r\n"
        "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
        "Access-Control-Allow-Headers: Content-Type\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode() + body)


async def _in_thread(fn, *a):
    return await asyncio.get_running_loop().run_in_executor(None, fn, *a)


async def _apply_radio(v, backup, what):
    global _radio_changed_at
    _radio_changed_at = time.time()
    await _in_thread(_write_radio, v, backup)
    log.info("RADIO %s: %.3f MHz / %g kHz / SF%d / CR%d -> restart rnsd", what,
             v["frequency"] / 1e6, v["bandwidth"] / 1000, v["spreadingfactor"], v["codingrate"])
    r = await _in_thread(lambda: _run(["sudo", "-n", "systemctl", "restart", "rnsd"], 90))
    if r.returncode != 0:
        return {"ok": False, "message": "config written, but rnsd restart failed: " + r.stderr.strip()}, "500 Internal Server Error"
    return {"ok": True, "message": "rnsd restarted", "config": v, "config_bitrate": _bitrate(v)}, "200 OK"


async def handle_api(method, path, body):
    """Returns (data, status)."""
    if method == "GET" and path == "/api/services":
        out = []
        for s in SERVICES:
            row = dict(s, status=await _in_thread(_svc_status, s["name"]))
            if s["name"] == "rnsd":
                row["version"] = await _in_thread(_rnsd_version) if row["status"] == "active" else None
            out.append(row)
        return out, "200 OK"

    m = re.fullmatch(r"/api/service/([\w-]+)/(\w+)", path)
    if method == "POST" and m:
        name, action = m.groups()
        svc = SVC_BY_NAME.get(name)
        if not svc or action not in svc["actions"]:
            return {"ok": False, "message": "Not allowed"}, "403 Forbidden"
        cmd = {"start":   ["systemctl", "enable", "--now", name],
               "stop":    ["systemctl", "disable", "--now", name],
               "restart": ["systemctl", "restart", name]}[action]
        r = await _in_thread(lambda: _run(["sudo", "-n"] + cmd, 90))
        ok = r.returncode == 0
        log.info("%s %s -> %s", action.upper(), name, "ok" if ok else r.stderr.strip())
        return {"ok": ok, "message": r.stderr.strip() or action + "ed"}, "200 OK"

    if method == "GET" and path == "/api/radio":
        try:
            cfg = _read_radio()
        except Exception as e:
            return {"ok": False, "message": str(e)}, "500 Internal Server Error"
        undo = None
        baks = _backups()
        if baks:
            try:
                undo = _read_radio(baks[-1].read_text())
            except Exception:
                undo = None
        return {"ok": True, "config": cfg, "config_bitrate": _bitrate(cfg),
                "live": await _in_thread(_get_rnode), "busy": radio_lock.locked(), "undo": undo,
                "presets": PRESETS, "bandwidths": [b for b in BANDWIDTHS if b <= BAND_HI - BAND_LO],
                "sfs": list(SFS), "crs": list(CRS), "band": [BAND_LO, BAND_HI]}, "200 OK"

    if method == "POST" and path == "/api/radio":
        if radio_lock.locked():
            return {"ok": False, "message": "a change is already running"}, "409 Conflict"
        async with radio_lock:
            try:
                v = _check_radio(json.loads(body))
            except ValueError as e:
                return {"ok": False, "message": str(e)}, "400 Bad Request"
            except Exception:
                return {"ok": False, "message": "bad request"}, "400 Bad Request"
            try:
                if v == _read_radio():
                    return {"ok": False, "message": "these are the settings already in use"}, "400 Bad Request"
                return await _apply_radio(v, True, "apply")
            except Exception as e:
                return {"ok": False, "message": str(e)}, "500 Internal Server Error"

    if method == "POST" and path == "/api/radio/undo":
        if radio_lock.locked():
            return {"ok": False, "message": "a change is already running"}, "409 Conflict"
        async with radio_lock:
            baks = _backups()
            if not baks:
                return {"ok": False, "message": "nothing to undo"}, "400 Bad Request"
            try:
                v = _read_radio(baks[-1].read_text())
                data, status = await _apply_radio(v, False, "undo")
                if data["ok"]:
                    baks[-1].unlink()   # used up: the next Undo goes one further back
                return data, status
            except Exception as e:
                return {"ok": False, "message": str(e)}, "500 Internal Server Error"

    if method == "POST" and path == "/api/clear-announces":
        ok1, r1 = await _in_thread(_post_local, "http://127.0.0.1:8082/clear-announces")
        ok2, r2 = await _in_thread(_post_local, "http://127.0.0.1:8086/reset")
        log.info("Clear announce lists: rns-web %s, rns-map %s", ok1, ok2)
        parts = ["chat list: " + ("%d cleared" % r1.get("cleared", 0) if ok1 else "rns-web not reachable"),
                 "map: " + ("reset" if ok2 else "rns-map not reachable")]
        return {"ok": ok1 and ok2, "message": "; ".join(parts)}, "200 OK"

    if method == "POST" and path in ("/api/reboot", "/api/shutdown"):
        what = "-r" if path == "/api/reboot" else "-h"
        log.info("%s requested from the :8084 page", "Reboot" if what == "-r" else "Shutdown")
        asyncio.get_running_loop().call_later(1, lambda: subprocess.Popen(["sudo", "shutdown", what, "now"]))
        return {"ok": True, "message": "Restarting raspi20…" if what == "-r" else "Powering off raspi20…"}, "200 OK"

    return {"ok": False, "message": "not found"}, "404 Not Found"

# ── Request handler ───────────────────────────────────────────────────────────

async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        data = await reader.read(8192)
        if not data:
            return
        # the body can arrive after the headers: read up to Content-Length
        head, sep, rest = data.partition(b"\r\n\r\n")
        m = re.search(rb"(?im)^content-length:\s*(\d+)", head)
        want = min(int(m.group(1)), 65536) if m else 0
        while sep and len(rest) < want:
            more = await asyncio.wait_for(reader.read(want - len(rest)), 5)
            if not more:
                break
            rest += more
        data = head + sep + rest
        raw = data.decode("utf-8", errors="replace")

        first = raw.split("\r\n")[0].split()
        if len(first) < 2:
            return
        method = first[0]
        path   = first[1].split("?")[0]

        if path.startswith("/api/") and method == "OPTIONS":
            api_resp(writer, {"ok": True})
            await writer.drain()
            return
        if path.startswith("/api/") and not path.startswith("/api/notes"):
            if method == "POST":
                log.info("%s %s", method, path)   # the page polls the GETs every 5 s
            data, status = await handle_api(method, path, get_body(raw))
            api_resp(writer, data, status)
            await writer.drain()
            return

        log.info("%s %s", method, path)

        # ── Static HTML files ─────────────────────────────────────────────
        if method == "GET" and path in ("/", "/landing.html"):
            ok_html(writer, SERVE_DIR / "landing.html")

        elif method == "GET" and path == "/notes.html":
            ok_html(writer, SERVE_DIR / "notes.html")

        elif method == "GET" and path == "/textsize.js":
            try:
                resp(writer, "200 OK", "application/javascript",
                     (SERVE_DIR / "textsize.js").read_bytes())
            except FileNotFoundError:
                not_found(writer)

        # ── Quick notepad (single text file) ─────────────────────────────
        elif method == "GET" and path == "/notes":
            text = NOTES_TXT.read_text(encoding="utf-8") if NOTES_TXT.exists() else ""
            ok_text(writer, text)

        elif method == "POST" and path == "/notes":
            body = get_body(raw)
            NOTES_TXT.write_text(body, encoding="utf-8")
            ok_text(writer, "ok")

        # ── Keep-style notes API ──────────────────────────────────────────
        elif method == "GET" and path == "/api/notes":
            ok_json(writer, load_notes())

        elif method == "POST" and path == "/api/notes":
            body = get_body(raw).strip()
            try:
                data = json.loads(body)
            except Exception:
                data = {"content": body}
            note = {
                "id":      str(uuid.uuid4()),
                "title":   data.get("title", ""),
                "content": data.get("content", ""),
                "ts":      time.time(),
            }
            notes = load_notes()
            notes.append(note)
            save_notes(notes)
            ok_json(writer, note)

        elif method == "PUT" and path.startswith("/api/notes/"):
            note_id = path[len("/api/notes/"):]
            body = get_body(raw).strip()
            try:
                data = json.loads(body)
            except Exception:
                data = {}
            notes = load_notes()
            updated = None
            for n in notes:
                if n["id"] == note_id:
                    n["title"]   = data.get("title",   n.get("title", ""))
                    n["content"] = data.get("content", n.get("content", ""))
                    n["ts"]      = time.time()
                    updated = n
                    break
            if updated:
                save_notes(notes)
                ok_json(writer, updated)
            else:
                not_found(writer)

        elif method == "DELETE" and path.startswith("/api/notes/"):
            note_id = path[len("/api/notes/"):]
            notes = load_notes()
            before = len(notes)
            notes = [n for n in notes if n["id"] != note_id]
            save_notes(notes)
            if len(notes) < before:
                ok_json(writer, {"deleted": note_id})
            else:
                not_found(writer)

        # ── Shutdown ──────────────────────────────────────────────────────
        elif method == "POST" and path == "/shutdown":
            ok_text(writer, "shutting down")
            await writer.drain()
            log.info("Shutdown requested")
            subprocess.Popen(["sudo", "shutdown", "-h", "now"])

        # ── Reboot ────────────────────────────────────────────────────────
        elif method == "POST" and path == "/reboot":
            ok_text(writer, "rebooting")
            await writer.drain()
            log.info("Reboot requested")
            subprocess.Popen(["sudo", "shutdown", "-r", "now"])

        else:
            not_found(writer)

        await writer.drain()

    except Exception as e:
        log.error("Handler error: %s", e)
    finally:
        writer.close()


# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    server = await asyncio.start_server(handle, HTTP_HOST, HTTP_PORT)
    log.info("Landing server on http://%s:%d", HTTP_HOST, HTTP_PORT)
    async with server:
        await server.serve_forever()

if __name__ == "__main__":
    asyncio.run(main())
