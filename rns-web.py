#!/usr/bin/env python3
"""
rns-web.py — Reticulum/LXMF web bridge for Raspberry Pi Zero 2W

Serves a browser UI showing live RNS announces and LXMF messages.
Runs headless alongside rnsd. No display required.

Ports:
    8082  HTTP  — serves rns-index.html
    8083  WS    — pushes live JSON events, receives commands
    8084  HTTP  — combined iframe page (RNS left, SDR right)
    8085  WS    — terminal (shell command execution)
    POST :8082/clear-announces — forget all announces (the "Clear announce
          lists" button on :8084 calls it via landing-server.py, with rns-map /reset)

Dependencies (install in venv):
    rns==1.1.3  LXMF==0.9.3  websockets peewee<4.0.0  msgpack==1.1.2

Usage:
    source ~/rns-web-venv/bin/activate
    python3 rns-web.py
"""

import asyncio
import json
import logging
import os
import pty
import fcntl
import struct
import termios
import sqlite3
import time
import threading
from pathlib import Path

import RNS
import LXMF
import websockets
from websockets import serve as ws_serve

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("rns-web")

# ── Configuration ─────────────────────────────────────────────────────────────
BASE_DIR          = Path(__file__).parent
HTML_PATH         = BASE_DIR / "rns-index.html"
DB_PATH           = BASE_DIR / "messages.db"
STORAGE_PATH      = str(BASE_DIR / "lxmf-storage")
DISPLAY_NAME      = "raspi20"
HTTP_PORT         = 8082
WS_PORT           = 8083
COMBINED_PORT     = 8084
TERMINAL_PORT     = 8085
TERM_PAGE_PORT    = 8087
ANNOUNCE_INTERVAL = 900             # seconds — 15 minutes

# ── Globals ───────────────────────────────────────────────────────────────────
_loop: asyncio.AbstractEventLoop = None
_clients: set = set()
_clients_lock = threading.Lock()
# Sent with "identity": an open page that reconnects to a restarted rns-web
# reloads itself, so it never keeps running old page code after an update.
SERVER_STARTED = time.time()
_announces: dict = {}               # hash_hex → announce dict
_announces_lock = threading.Lock()
_router: LXMF.LXMRouter = None
_local_dest = None                  # our LXMF delivery destination

# ── Display name sanitisation ─────────────────────────────────────────────────

def sanitise_name(raw: str, fallback: str) -> str:
    if not raw:
        return fallback
    cleaned = "".join(c for c in raw if c.isprintable())
    cleaned = cleaned.strip()
    if not cleaned:
        return fallback
    non_ascii = sum(1 for c in cleaned if ord(c) > 127)
    if len(cleaned) > 0 and non_ascii / len(cleaned) > 0.25:
        return fallback
    return cleaned

def name_from_app_data(app_data) -> str:
    """Display name from announce app_data ("" if none).
    LXMF sends a msgpack list [name, stamp_cost, ...] (LXMF >= 1.3: more items
    plus trailing data); propagation nodes [enabled, timebase, ..., {1: name}];
    NomadNet nodes and old LXMF plain UTF-8. Only a fixarray first byte
    (0x90-0x9f, never valid at the start of UTF-8) means msgpack, otherwise a
    text name is misread ("Ding..." -> 68). Only the first object is read, and
    strict_map_key=False allows the propagation metadata's integer keys."""
    if not app_data:
        return ""
    try:
        import msgpack
        if 0x90 <= app_data[0] <= 0x9f:
            _up = msgpack.Unpacker(strict_map_key=False)
            _up.feed(app_data)
            decoded = next(_up)
            v = None
            if isinstance(decoded, list) and decoded:
                v = decoded[0]
                if not isinstance(v, (bytes, str)):
                    meta = next((x for x in reversed(decoded) if isinstance(x, dict)), {})
                    v = meta.get(1)
            return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else (v if isinstance(v, str) else "")
        return app_data.decode("utf-8", errors="replace")
    except Exception:
        try:
            return app_data.decode("utf-8", errors="replace")
        except Exception:
            return ""

def known_name(hash_hex: str) -> str:
    """Name from Reticulum's stored announce data (survives rns-web restarts),
    for senders/conversations stored without a name. "" if unknown."""
    try:
        app = RNS.Identity.recall_app_data(bytes.fromhex(hash_hex))
        return sanitise_name(name_from_app_data(app), "")
    except Exception:
        return ""


# ── Hash deduplication ────────────────────────────────────────────────────────
_canonical_hash: dict = {}
_canonical_lock = threading.Lock()

def _is_lxmf_delivery(hash_hex: str) -> bool:
    """True if hash_hex is the lxmf.delivery destination of a known identity."""
    try:
        h = bytes.fromhex(hash_hex)
        ident = RNS.Identity.recall(h)
        return ident is not None and RNS.Destination.hash(ident, "lxmf", "delivery") == h
    except Exception:
        return False

def canonical_peer_hash(peer_hash: str, peer_name: str, is_lxmf: bool = False) -> str:
    """One list entry per display name. An lxmf.delivery hash always wins over
    another destination type with the same name (e.g. a NomadNet node), so chat
    and Ping use the LXMF address whichever announce arrived first."""
    if not peer_name:
        return peer_hash
    replaced = None
    with _canonical_lock:
        if peer_name not in _canonical_hash:
            _canonical_hash[peer_name] = peer_hash
            log.info("Canonical hash for '%s' → %s", peer_name, peer_hash[:12])
        elif (is_lxmf and _canonical_hash[peer_name] != peer_hash
              and not _is_lxmf_delivery(_canonical_hash[peer_name])):
            replaced = _canonical_hash[peer_name]
            _canonical_hash[peer_name] = peer_hash
            log.info("Canonical hash for '%s' → %s (LXMF replaces %s)",
                     peer_name, peer_hash[:12], replaced[:12])
        canon = _canonical_hash[peer_name]
    if replaced:
        _rehome_peer(replaced, canon)
    if canon != peer_hash:
        log.info("Dedup: %s → %s (%s)", peer_hash[:12], canon[:12], peer_name)
    return canon

def _rehome_peer(old: str, new: str):
    """Move a peer's list entry + stored messages from old to new hash."""
    try:
        with _announces_lock:
            _announces.pop(old, None)
        conn = db_connect()
        n = conn.execute("UPDATE messages SET peer_hash=? WHERE peer_hash=?", (new, old)).rowcount
        conn.commit(); conn.close()
        if n:
            log.info("Moved %d stored messages %s → %s", n, old[:12], new[:12])
        _broadcast_from_thread({"type": "announce_remove", "hash": old, "new_hash": new})
    except Exception as e:
        log.warning("rehome %s → %s failed: %s", old[:12], new[:12], e)

# ── SQLite helpers ────────────────────────────────────────────────────────────

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def db_init():
    conn = db_connect()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          REAL    NOT NULL,
            direction   TEXT    NOT NULL,
            peer_hash   TEXT    NOT NULL,
            peer_name   TEXT,
            title       TEXT,
            content     TEXT,
            status      TEXT DEFAULT 'sent',
            msg_hash    TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_messages_peer ON messages(peer_hash);
        CREATE INDEX IF NOT EXISTS idx_messages_hash ON messages(msg_hash);
    """)
    conn.commit()
    conn.close()
    log.info("Database ready: %s", DB_PATH)

def db_load_canonical_hashes():
    conn = db_connect()
    rows = conn.execute(
        "SELECT peer_hash, peer_name, MIN(ts) as first_ts "
        "FROM messages WHERE peer_name != '' "
        "GROUP BY peer_name ORDER BY first_ts ASC"
    ).fetchall()
    conn.close()
    with _canonical_lock:
        for row in rows:
            name = row["peer_name"]
            if name and name not in _canonical_hash:
                _canonical_hash[name] = row["peer_hash"]
    log.info("Loaded %d canonical hash entries from history", len(_canonical_hash))

def db_save_message(direction, peer_hash, peer_name, title, content,
                    ts=None, msg_hash=None) -> int:
    conn = db_connect()
    cur = conn.execute(
        "INSERT INTO messages (ts, direction, peer_hash, peer_name, title, content, msg_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ts or time.time(), direction, peer_hash,
         peer_name or "", title or "", content or "", msg_hash)
    )
    row_id = cur.lastrowid
    conn.commit()
    conn.close()
    return row_id

def db_update_status(msg_hash: str, status: str):
    conn = db_connect()
    conn.execute(
        "UPDATE messages SET status=? WHERE msg_hash=?",
        (status, msg_hash)
    )
    conn.commit()
    conn.close()

def db_get_conversation(peer_hash: str, limit=100) -> list:
    conn = db_connect()
    rows = conn.execute(
        "SELECT * FROM messages WHERE peer_hash=? ORDER BY ts DESC LIMIT ?",
        (peer_hash, limit)
    ).fetchall()
    conn.close()
    return [dict(r) for r in reversed(rows)]

CLEARED_AT_FILE = BASE_DIR / "announces-cleared-at"   # "Clear announce lists" time

def _cleared_at() -> float:
    try:
        return float(CLEARED_AT_FILE.read_text().strip())
    except Exception:
        return 0.0

def db_get_conversations() -> list:
    """Chat partners for the Announces list: only those with a message since
    the last "Clear announce lists" (older messages stay in the DB)."""
    conn = db_connect()
    rows = conn.execute("""
        SELECT peer_hash, peer_name, direction, content, MAX(ts) as ts
        FROM messages
        GROUP BY peer_hash
        HAVING MAX(ts) > ?
        ORDER BY ts DESC
    """, (_cleared_at(),)).fetchall()
    conn.close()
    convs = [dict(r) for r in rows]
    for c in convs:
        if not c.get("peer_name"):
            # stored without a name (sender unknown when the message arrived)
            c["peer_name"] = known_name(c["peer_hash"])
    return convs

# ── WebSocket broadcast ───────────────────────────────────────────────────────

def _broadcast_from_thread(msg: dict):
    if _loop is None:
        return
    payload = json.dumps(msg)
    _loop.call_soon_threadsafe(_schedule_broadcast, payload)

def _schedule_broadcast(payload: str):
    asyncio.ensure_future(_broadcast(payload))

async def _broadcast(payload: str):
    with _clients_lock:
        clients = set(_clients)
    if not clients:
        return
    dead = set()
    for ws in clients:
        try:
            await ws.send(payload)
        except Exception:
            dead.add(ws)
    if dead:
        with _clients_lock:
            _clients.difference_update(dead)

# ── Auto-announce task ────────────────────────────────────────────────────────

def do_announce():
    global _local_dest
    if _local_dest is None:
        return
    try:
        _local_dest.announce()
        log.info("Announced — %s (%s)", DISPLAY_NAME, _local_dest.hash.hex()[:12])
        _broadcast_from_thread({
            "type": "announce_sent",
            "ts":   time.time(),
            "name": DISPLAY_NAME,
            "hash": _local_dest.hash.hex(),
        })
    except Exception as e:
        log.error("Announce error: %s", e)

async def auto_announce_loop():
    await asyncio.sleep(5)
    do_announce()
    while True:
        await asyncio.sleep(ANNOUNCE_INTERVAL)
        do_announce()

# ── Noise floor poller ────────────────────────────────────────────────────────

import re as _re
import shutil as _shutil

RNODE_STATE = Path("/dev/shm/raspi20-rnode.json")   # read by landing-server.py (Radio pane)

def _parse_rnstatus_noise() -> tuple:
    """
    Run `rnstatus -j` once and pick out the RNode interface.
    Returns (noise_db: int|None,). Also writes RNODE_STATE (up, bitrate,
    noise, ts) so the landing server's Radio pane needs no rnstatus of its own.
    """
    rnstatus = _shutil.which("rnstatus") or str(Path(STORAGE_PATH).parent / "rns-web-venv" / "bin" / "rnstatus")
    state = {"ts": time.time(), "up": None, "bitrate": None, "noise": None}
    try:
        import subprocess
        result = subprocess.run(
            [rnstatus, "-j"],
            capture_output=True, text=True, timeout=5
        )
        data = json.loads(result.stdout)
        for i in data.get("interfaces", []):
            if i.get("type") == "RNodeInterface":
                state.update(up=bool(i.get("status")), bitrate=i.get("bitrate"),
                             noise=i.get("noise_floor"))
                break
    except Exception as e:
        log.debug("rnstatus error: %s", e)
    try:
        tmp = RNODE_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(RNODE_STATE)
    except Exception:
        pass
    noise_db = state["noise"]
    return (int(noise_db) if noise_db is not None else None,)

async def noise_poll_loop():
    """Poll rnstatus every second and broadcast noise_sample to all WS clients."""
    await asyncio.sleep(8)
    while True:
        try:
            (noise_db,) = await asyncio.get_event_loop().run_in_executor(
                None, _parse_rnstatus_noise
            )
            if noise_db is not None:
                _broadcast_from_thread({
                    "type":     "noise_sample",
                    "noise_db": noise_db,
                    "ts":       time.time(),
                })
        except Exception as e:
            log.debug("noise_poll_loop error: %s", e)
        await asyncio.sleep(1)

# ── RNS Announce handler ──────────────────────────────────────────────────────

class AnnounceHandler:
    aspect_filter = None

    def received_announce(self, destination_hash, announced_identity, app_data):
        hash_hex  = destination_hash.hex()
        disp_name = ""

        # Only destinations chat/Ping can use go into the list. MeshChat also
        # announces call.audio under the same name; listing that hash made
        # Ping say "unknown destination type" (and chat go to the wrong place).
        kind = None
        for aspects in PING_ASPECTS:
            if RNS.Destination.hash(announced_identity, *aspects) == destination_hash:
                kind = ".".join(aspects)
                break
        if kind is None:
            log.debug("Announce ignored (not LXMF/NomadNet): %s", hash_hex[:12])
            return

        disp_name = name_from_app_data(app_data)

        disp_name = sanitise_name(disp_name, hash_hex[:12] + "…")
        canon = canonical_peer_hash(hash_hex, disp_name, is_lxmf=(kind == "lxmf.delivery"))

        raw_hops = RNS.Transport.hops_to(destination_hash)
        hops = raw_hops if (raw_hops is not None and 0 <= raw_hops <= 32) else -1

        entry = {
            "hash": canon,
            "name": disp_name,
            "hops": hops,
            "ts":   time.time(),
        }

        with _announces_lock:
            _announces[canon] = entry

        log.info("Announce: %s  %s  hops=%s",
                 hash_hex[:12], entry["name"], entry["hops"])

        _broadcast_from_thread({
            "type":     "announce",
            "announce": entry,
        })

# ── LXMF delivery callback ────────────────────────────────────────────────────

def lxmf_delivery(message: LXMF.LXMessage):
    try:
        raw_hash  = message.source_hash.hex()
        peer_name = ""

        with _announces_lock:
            entry = _announces.get(raw_hash) or _announces.get(
                canonical_peer_hash(raw_hash, "")
            )
            if entry:
                peer_name = entry.get("name", "")

        if not peer_name:
            with _canonical_lock:
                for name, canon in _canonical_hash.items():
                    if canon == raw_hash or raw_hash == canon:
                        peer_name = name
                        break

        if not peer_name:
            # Not in this run's announce list (e.g. rns-web restarted since the
            # sender's last announce): use Reticulum's stored announce data.
            peer_name = known_name(raw_hash)

        canon_hash = canonical_peer_hash(raw_hash, peer_name, is_lxmf=True)

        title   = message.title.decode("utf-8", errors="replace") if message.title else ""
        content = message.content.decode("utf-8", errors="replace") if message.content else ""
        ts      = message.timestamp or time.time()

        log.info("LXMF in from %s (canon %s)  '%s'",
                 raw_hash[:12], canon_hash[:12], content[:40])

        db_save_message("in", canon_hash, peer_name, title, content, ts)

        _broadcast_from_thread({
            "type": "message",
            "msg": {
                "direction": "in",
                "peer_hash": canon_hash,
                "peer_name": peer_name,
                "title":     title,
                "content":   content,
                "ts":        ts,
                "status":    "received",
            }
        })
    except Exception as e:
        log.error("lxmf_delivery error: %s", e)

# ── LXMF receipt callback ─────────────────────────────────────────────────────

def lxmf_receipt(receipt):
    try:
        msg_hash = receipt.hash.hex() if hasattr(receipt, "hash") else None
        if msg_hash is None:
            return
        log.info("Delivery receipt: %s → delivered", msg_hash[:12])
        db_update_status(msg_hash, "delivered")
        _broadcast_from_thread({
            "type":     "receipt",
            "msg_hash": msg_hash,
            "status":   "delivered",
        })
    except Exception as e:
        log.error("lxmf_receipt error: %s", e)

# ── Send LXMF message ─────────────────────────────────────────────────────────

def send_lxmf(dest_hash_hex: str, content: str, title: str = "") -> bool:
    global _router, _local_dest
    try:
        dest_hash     = bytes.fromhex(dest_hash_hex)
        dest_identity = RNS.Identity.recall(dest_hash)
        if dest_identity is None:
            log.warning("No identity for %s — cannot send", dest_hash_hex[:12])
            return False

        dest = RNS.Destination(
            dest_identity,
            RNS.Destination.OUT,
            RNS.Destination.SINGLE,
            "lxmf",
            "delivery",
        )

        lxm = LXMF.LXMessage(
            dest,
            _local_dest,
            content.encode("utf-8"),
            title.encode("utf-8") if title else b"",
            desired_method=LXMF.LXMessage.DIRECT,
        )
        lxm.register_delivery_callback(lxmf_receipt)
        _router.handle_outbound(lxm)

        msg_hash = lxm.hash.hex() if hasattr(lxm, "hash") and lxm.hash else None

        with _announces_lock:
            entry = _announces.get(dest_hash_hex, {})
        peer_name = entry.get("name", "")

        db_save_message("out", dest_hash_hex, peer_name, title, content,
                        msg_hash=msg_hash)

        _broadcast_from_thread({
            "type": "message",
            "msg": {
                "direction": "out",
                "peer_hash": dest_hash_hex,
                "peer_name": peer_name,
                "title":     title,
                "content":   content,
                "ts":        time.time(),
                "status":    "sent",
                "msg_hash":  msg_hash,
            }
        })

        log.info("LXMF out → %s  '%s'", dest_hash_hex[:12], content[:40])
        return True

    except Exception as e:
        log.error("send_lxmf error: %s", e)
        return False

def clear_announces() -> int:
    """Forget every announce heard so far (the list on :8082), chat partners
    included. Messages stay in messages.db; a partner comes back in the list
    with its full history when it announces or sends a message again."""
    with _announces_lock:
        n = len(_announces)
        _announces.clear()
    CLEARED_AT_FILE.write_text("%f\n" % time.time())   # hides chat partners too, survives restarts
    _broadcast_from_thread({"type": "announces_cleared"})
    log.info("Announce list cleared (%d entries)", n)
    return n

# ── Ping (button next to the selected node) ──────────────────────────────────
# Reticulum has no ping that every node answers (rnprobe only works where
# probes are switched on). Every LXMF / NomadNet / propagation destination
# does accept a link, so a ping = find a path, open a link, time the round
# trip, close the link. About 4 small packets on air, no message.

PING_ASPECTS = [("lxmf", "delivery"), ("lxmf", "propagation"), ("nomadnetwork", "node")]
PING_PATH_TIMEOUT = 30    # s to wait for a path / the node's identity
PING_LINK_TIMEOUT = 60    # s to wait for the link (slow LoRa settings, several hops)
_ping_lock = threading.Lock()


def ping_node(dest_hex: str, status) -> dict:
    """Blocking; status(text) reports progress. Returns the result dict."""
    try:
        dest_hash = bytes.fromhex(dest_hex)
    except ValueError:
        return {"ok": False, "error": "not a destination hash"}
    if _local_dest and dest_hash == _local_dest.hash:
        return {"ok": False, "error": "that is this node itself"}

    t0 = time.time()
    path_requested = False
    if not RNS.Transport.has_path(dest_hash) or RNS.Identity.recall(dest_hash) is None:
        status("No path known: requesting one…")
        RNS.Transport.request_path(dest_hash)
        path_requested = True
        while time.time() - t0 < PING_PATH_TIMEOUT:
            if RNS.Transport.has_path(dest_hash) and RNS.Identity.recall(dest_hash) is not None:
                break
            time.sleep(0.2)
        else:
            return {"ok": False, "error": "no path found within %d s (node off air, or out of reach)"
                    % PING_PATH_TIMEOUT, "path_requested": True}
    path_s = time.time() - t0

    identity = RNS.Identity.recall(dest_hash)
    destination = None
    for aspects in PING_ASPECTS:
        d = RNS.Destination(identity, RNS.Destination.OUT, RNS.Destination.SINGLE, *aspects)
        if d.hash == dest_hash:
            destination, kind = d, ".".join(aspects)
            break
    if destination is None:
        # Safety net: some other destination of a known node was selected
        # (e.g. MeshChat's call.audio). Ping the same identity's LXMF address.
        alt = RNS.Destination.hash(identity, "lxmf", "delivery")
        if alt != dest_hash:
            status("Selected hash is not LXMF/NomadNet: pinging the same node's LXMF address <%s>" % alt.hex())
            result = ping_node(alt.hex(), status)
            result["pinged_instead"] = alt.hex()
            return result
        return {"ok": False, "error": "unknown destination type (not LXMF or NomadNet)"}

    hops = RNS.Transport.hops_to(dest_hash)
    # rns-web is a shared-instance client: its own next hop is always the
    # local socket. Ask rnsd (RPC) for the real interface and next hop.
    iface_name, next_hop = "?", None
    try:
        ret = RNS.Reticulum.get_instance()
        iface_name = ret.get_next_hop_if_name(dest_hash) or "?"
        nh = ret.get_next_hop(dest_hash)
        if nh and nh != dest_hash and (hops or 0) > 1:   # 1 hop = no relay
            next_hop = nh.hex()
    except Exception as e:
        log.debug("ping: next hop lookup failed: %s", e)
    status("Path: %s hop%s via %s%s. Opening a link…" % (
        hops, "" if hops == 1 else "s", iface_name,
        (", next hop <%s>" % next_hop) if next_hop else ""))

    up, down = threading.Event(), threading.Event()
    t1 = time.time()
    link = RNS.Link(destination, established_callback=lambda l: up.set(),
                    closed_callback=lambda l: down.set())
    # RSSI / SNR / quality of the link proof as our RNode received it (the
    # last hop, towards us). rnsd has them; RNS asks it by packet hash.
    link.track_phy_stats(True)
    while not up.is_set() and not down.is_set() and time.time() - t1 < PING_LINK_TIMEOUT:
        time.sleep(0.05)
    link_s = time.time() - t1
    result = {"kind": kind, "hops": hops, "iface": iface_name, "next_hop": next_hop,
              "path_requested": path_requested, "path_s": round(path_s, 2)}
    if up.is_set():
        rtt = link.rtt
        def num(v, nd=1):
            try:
                return round(float(v), nd) if v is not None else None
            except (TypeError, ValueError):
                return None
        rate = link.get_establishment_rate()
        result.update(ok=True, rtt_ms=round(rtt * 1000) if rtt else None,
                      link_s=round(link_s, 2),
                      rssi=num(link.get_rssi(), 0), snr=num(link.get_snr()),
                      q=num(link.get_q(), 0), est_bps=num(rate, 0))
        link.teardown()
    else:
        try:
            link.teardown()
        except Exception:
            pass
        result.update(ok=False, error="no answer: link not established after %.0f s" % link_s)
    log.info("Ping %s: %s", dest_hex[:12], result)
    return result


async def run_ping(ws, dest_hex: str):
    loop = asyncio.get_event_loop()

    def status(text):
        asyncio.run_coroutine_threadsafe(
            ws.send(json.dumps({"type": "ping_status", "dest": dest_hex, "text": text})), loop)

    if not _ping_lock.acquire(blocking=False):
        await ws.send(json.dumps({"type": "ping_result", "dest": dest_hex,
                                  "result": {"ok": False, "error": "another ping is running"}}))
        return
    try:
        result = await loop.run_in_executor(None, ping_node, dest_hex, status)
    except Exception as e:
        result = {"ok": False, "error": str(e)}
    finally:
        _ping_lock.release()
    try:
        await ws.send(json.dumps({"type": "ping_result", "dest": dest_hex, "result": result}))
    except Exception:
        pass

# ── WebSocket command handler ─────────────────────────────────────────────────

async def handle_ws_command(ws, text: str):
    try:
        cmd = json.loads(text)
    except json.JSONDecodeError:
        return

    action = cmd.get("cmd")

    if action == "get_announces":
        with _announces_lock:
            announces = list(_announces.values())
        announces.sort(key=lambda a: a["ts"], reverse=True)
        await ws.send(json.dumps({"type": "announces", "announces": announces}))

    elif action == "get_conversations":
        convs = db_get_conversations()
        await ws.send(json.dumps({"type": "conversations", "conversations": convs}))

    elif action == "get_messages":
        peer_hash = cmd.get("peer_hash", "")
        msgs = db_get_conversation(peer_hash)
        await ws.send(json.dumps({
            "type": "conversation", "peer_hash": peer_hash, "messages": msgs
        }))

    elif action == "send":
        dest  = cmd.get("dest", "")
        body  = cmd.get("content", "").strip()
        title = cmd.get("title", "")
        if dest and body:
            ok = send_lxmf(dest, body, title)
            await ws.send(json.dumps({"type": "send_result", "ok": ok, "dest": dest}))

    elif action == "ping":
        # own task: the socket keeps working while the ping waits on the radio
        asyncio.ensure_future(run_ping(ws, cmd.get("dest", "")))

    elif action == "announce_now":
        await asyncio.get_event_loop().run_in_executor(None, do_announce)

    elif action == "get_identity":
        if _local_dest:
            await ws.send(json.dumps({
                "type": "identity",
                "hash": _local_dest.hash.hex(),
                "name": DISPLAY_NAME,
                "started": SERVER_STARTED,
            }))

# ── WebSocket connection handler ──────────────────────────────────────────────

async def ws_handler(ws):
    with _clients_lock:
        _clients.add(ws)
    log.info("WS client connected: %s", ws.remote_address)

    with _announces_lock:
        announces = list(_announces.values())
    announces.sort(key=lambda a: a["ts"], reverse=True)
    await ws.send(json.dumps({"type": "announces", "announces": announces}))

    convs = db_get_conversations()
    await ws.send(json.dumps({"type": "conversations", "conversations": convs}))

    if _local_dest:
        await ws.send(json.dumps({
            "type": "identity",
            "hash": _local_dest.hash.hex(),
            "name": DISPLAY_NAME,
            "started": SERVER_STARTED,
        }))

    try:
        async for text in ws:
            await handle_ws_command(ws, text)
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        with _clients_lock:
            _clients.discard(ws)
        log.info("WS client disconnected: %s", ws.remote_address)

# ── HTTP server ───────────────────────────────────────────────────────────────

STATIC_FILES = {
    "/xterm.js":       ("application/javascript", Path("/home/user/xterm.min.js")),
    "/xterm.css":      ("text/css",               Path("/home/user/xterm.min.css")),
    "/addon-fit.js":   ("application/javascript", Path("/home/user/addon-fit.min.js")),
    "/textsize.js":    ("application/javascript", Path("/home/user/textsize.js")),
}

async def http_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        raw = await reader.read(4096)
        path = "/"
        try:
            first_line = raw.split(b"\r\n")[0].decode()
            path = first_line.split(" ")[1]
        except Exception:
            pass

        method = raw.split(b" ", 1)[0]
        if method == b"POST" and path == "/clear-announces":
            n = clear_announces()
            body = json.dumps({"ok": True, "cleared": n}).encode()
            header = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode()
        elif path in STATIC_FILES:
            mime, fpath = STATIC_FILES[path]
            try:
                body = fpath.read_bytes()
            except FileNotFoundError:
                body = b"/* not found */"
            header = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Type: {mime}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Access-Control-Allow-Origin: *\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode()
        else:
            try:
                body = HTML_PATH.read_bytes()
            except FileNotFoundError:
                body = b"<h1>rns-index.html not found</h1>"
            header = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode()
        writer.write(header + body)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()

# ── Combined page HTTP handler ────────────────────────────────────────────────

COMBINED_HTML = rb"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RNS + SDR</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { background: #0a0a0a; width: 100%; height: 100%; overflow: hidden; font-family: monospace; }
#container { display: flex; width: 100%; height: 100vh; flex-direction: row; }
#left-col { width: 55%; min-width: 520px; flex-shrink: 0; display: flex; flex-direction: column; height: 100%; }
#sdr-frame { border: none; width: 100%; flex-shrink: 0; height: 40%; }
#left-divider { height: 4px; background: #222233; cursor: row-resize; flex-shrink: 0; }
#map-frame { border: none; width: 100%; flex: 1; min-height: 0; }
#divider { width: 4px; background: #222233; cursor: col-resize; flex-shrink: 0; }
#right-col { flex: 1; min-width: 0; display: flex; flex-direction: column; height: 100%; }
#rns-frame { border: none; flex: 1; min-height: 0; width: 100%; }
#noise-panel { height: 95px; flex-shrink: 0; background: #0a0a0a; border-top: 2px solid #222233; display: flex; flex-direction: column; }
#noise-titlebar { display: flex; align-items: center; justify-content: space-between; padding: 3px 10px; background: #0d0d0d; border-bottom: 1px solid #1a1a1a; flex-shrink: 0; }
#noise-titlebar .noise-label { font-size: 10px; color: #aaaadd; text-transform: uppercase; letter-spacing: 0.06em; }
#noise-reading { font-size: 13px; color: #66dd66; font-weight: bold; letter-spacing: 1px; }
#noise-chart-container { flex: 1; min-height: 0; padding: 2px 4px; }
#noiseChart { width: 100% !important; height: 100% !important; display: block; }

/* Radio + Services panes (API on :80, landing-server.py) */
.pane { flex-shrink: 0; background: #0a0a0a; border-top: 2px solid #222233; color: #d8d8e8; font-size: 12px; }
.pane-title { display: flex; align-items: center; gap: 10px; padding: 3px 10px; background: #0d0d0d; border-bottom: 1px solid #1a1a1a;
              font-size: 10px; color: #aaaadd; text-transform: uppercase; letter-spacing: 0.06em; }
.pane-title .right { margin-left: auto; text-transform: none; letter-spacing: 0; color: #8888aa; }
#radio-now .on { color: #66dd66; } #radio-now .off { color: #ee6666; }
#radio-row { display: flex; align-items: center; gap: 8px; padding: 6px 10px 3px; flex-wrap: wrap; }
#radio-row label { color: #8888aa; display: flex; align-items: center; gap: 4px; }
#radio-row select, #radio-row input { font-family: monospace; font-size: 12px; background: #0d0f15; color: #d8d8e8;
    border: 1px solid #33354a; border-radius: 3px; padding: 2px 4px; }
#r-freq { width: 88px; }
#radio-row .btns { display: flex; gap: 6px; margin-left: auto; }
#radio-msg { font-size: 11px; padding: 0 10px 5px; min-height: 1.4em; color: #8888aa; }
#radio-msg.ok { color: #66dd66; } #radio-msg.err { color: #ee6666; } #radio-msg.busy { color: #ddaa44; }
.dot { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; background: #cccc00; }
.dot.active { background: #44ee44; box-shadow: 0 0 6px #44ee44; }
.dot.inactive { background: #444466; }
.dot.failed { background: #ee4444; box-shadow: 0 0 6px #ee4444; }
.svc-row { display: flex; align-items: center; gap: 8px; padding: 3px 10px; border-bottom: 1px solid #181a24; flex-wrap: wrap; }
.svc-label { flex: 1; min-width: 150px; }
.svc-ver { font-size: 11px; color: #66dd66; white-space: nowrap; }
.svc-state { width: 76px; font-size: 10px; letter-spacing: 1px; text-transform: uppercase; color: #8888aa; }
.svc-btns { display: flex; gap: 5px; }
.pane button { font-family: monospace; font-size: 11px; letter-spacing: 1px; padding: 2px 9px; border-radius: 3px; cursor: pointer; }
.b-start { border: 1px solid #2a6a2a; background: #0a1a0a; color: #66ee66; }
.b-stop { border: 1px solid #6a2a2a; background: #1a0a0a; color: #ee6666; }
.b-restart { border: 1px solid #664400; background: #1a1000; color: #ddaa44; }
.b-apply { border: 1px solid #2a4a8a; background: #0e1630; color: #88aaff; }
.b-clear { border: 1px solid #6a2a6a; background: #1a0a1a; color: #ee88ee; }
.pane button:disabled { opacity: .3; cursor: default; }
.protected { font-size: 10px; color: #555577; }
#sys-row { display: flex; gap: 8px; padding: 6px 10px; align-items: center; flex-wrap: wrap; }
#sys-msg { font-size: 11px; color: #ddaa44; }
</style>
</head>
<body>
<div id="container">
  <div id="left-col">
    <iframe id="sdr-frame" src="" title="SDR"></iframe>
    <div id="left-divider"></div>
    <iframe id="map-frame" src="" title="Node Map"></iframe>
  </div>
  <div id="divider"></div>
  <div id="right-col">
    <iframe id="rns-frame" src="" title="RNS Live"></iframe>
    <div id="noise-panel">
      <div id="noise-titlebar">
        <span class="noise-label">RNode Noise Floor &mdash; 5 min</span>
        <span id="noise-reading">-- dBm</span>
      </div>
      <div id="noise-chart-container">
        <canvas id="noiseChart"></canvas>
      </div>
    </div>
    <div class="pane" id="radio-pane">
      <div class="pane-title">Radio <span class="right" id="radio-now">&mdash;</span></div>
      <div id="radio-row">
        <label>Preset <select id="r-preset"></select></label>
        <label>Freq <input id="r-freq" type="number" step="0.001" min="869.400" max="869.650"> MHz</label>
        <label>BW <select id="r-bw"></select></label>
        <label>SF <select id="r-sf"></select></label>
        <label>CR <select id="r-cr"></select></label>
        <span class="btns">
          <button class="b-apply" id="r-apply" onclick="radioApply()">Apply</button>
          <button class="b-restart" id="r-undo" onclick="radioUndo()" disabled>&#8630; Undo last</button>
        </span>
      </div>
      <div id="radio-msg">869.400&ndash;869.650 MHz only. txpower stays as set. Apply restarts rnsd (chat + map back in ~30 s).</div>
    </div>
    <div class="pane" id="svc-pane">
      <div class="pane-title">Services <span class="right" id="tick"></span></div>
      <div id="svc-list"><div class="svc-row" style="color:#555577">Loading&hellip;</div></div>
      <div id="sys-row">
        <button class="b-clear" onclick="clearAnnounces()">&#10006; Clear announce lists</button>
        <button class="b-restart" onclick="sysAction('reboot')">&#8635; Restart Pi</button>
        <button class="b-stop" onclick="sysAction('shutdown')">&#9211; Power off Pi</button>
        <span id="sys-msg"></span>
      </div>
    </div>
  </div>
</div>
<script>
'use strict';
var wsHost = window.location.hostname;
var baseUrl = 'http://' + wsHost;

document.getElementById('sdr-frame').src = baseUrl + ':8080';
document.getElementById('map-frame').src = baseUrl + ':8086';
document.getElementById('rns-frame').src = baseUrl + ':8082';

var MAX_POINTS = 300;
var labels    = [];
var noiseData = [];
for (var i = 0; i < MAX_POINTS; i++) { labels.push(''); noiseData.push(null); }

var chart = null;
requestAnimationFrame(function() {
    chart = new Chart(document.getElementById('noiseChart').getContext('2d'), {
        type: 'line',
        data: { labels: labels, datasets: [
            { label: 'Noise Fl.', data: noiseData,
              borderColor: '#66dd66', borderWidth: 1.5,
              pointRadius: 0, tension: 0.2, fill: false, spanGaps: true },
        ]},
        options: {
            animation: false, responsive: true, maintainAspectRatio: false,
            plugins: { legend: { display: false }, tooltip: { enabled: false } },
            scales: {
                x: { display: false },
                y: { min: -120, max: -80,
                    ticks: { color: '#aaaadd', font: { size: 9, family: 'monospace' },
                             stepSize: 10, callback: function(v) { return v + ' dBm'; } },
                    grid: { color: '#1a1a2a' },
                    border: { color: '#2a2a5a' } },
            },
        },
    });
});

var noiseWs;
function connectNoise() {
    noiseWs = new WebSocket('ws://' + wsHost + ':8083');
    noiseWs.onclose = function() { setTimeout(connectNoise, 3000); };
    noiseWs.onmessage = function(e) {
        var msg; try { msg = JSON.parse(e.data); } catch(ex) { return; }
        if (msg.type !== 'noise_sample') return;
        noiseData.shift(); noiseData.push(msg.noise_db);
        labels.shift(); labels.push('');
        if (chart) chart.update('none');
        document.getElementById('noise-reading').textContent =
            msg.noise_db !== null ? msg.noise_db + ' dBm' : '-- dBm';
    };
}
connectNoise();

/* -- Radio + Services panes: API on port 80 (landing-server.py) ------------ */
var API = 'http://' + wsHost + '/api/';
function apiGet(p)  { return fetch(API + p, { cache: 'no-store' }).then(function (r) { return r.json(); }); }
function apiPost(p, body) {   // text/plain = no CORS preflight
    return fetch(API + p, { method: 'POST', headers: { 'Content-Type': 'text/plain' },
                            body: body ? JSON.stringify(body) : '' }).then(function (r) { return r.json(); });
}

var LABELS = { start: '&#9654; Start', stop: '&#9646;&#9646; Stop', restart: '&#8635; Restart' };
var lastStatus = {};
var FRAME_OF = { 'rns-web': ['rns-frame'], 'rns-map': ['map-frame'], 'sdr-ws': ['sdr-frame'], 'rnsd': ['rns-frame', 'map-frame'] };
function kind(s) { return (s === 'active' || s === 'inactive' || s === 'failed') ? s : 'unknown'; }
function reloadFrames(ids, ms) {
    setTimeout(function () { ids.forEach(function (id) { var f = document.getElementById(id); f.src = f.src; }); }, ms);
}

function renderServices(list) {
    var box = document.getElementById('svc-list');
    if (!box.dataset.built) {
        box.innerHTML = '';
        list.forEach(function (s) {
            var row = document.createElement('div');
            row.className = 'svc-row'; row.id = 'svc-' + s.name;
            var btns = s.actions.length ? s.actions.map(function (a) {
                return '<button class="b-' + a + '" data-a="' + a + '" onclick="svcAction(\'' + s.name + '\',\'' + a + '\')">' + LABELS[a] + '</button>';
            }).join('') : '<span class="protected">protected</span>';
            row.innerHTML = '<span class="dot"></span><span class="svc-label">' + s.label + '</span>' +
                            '<span class="svc-ver"></span><span class="svc-state"></span><span class="svc-btns">' + btns + '</span>';
            box.appendChild(row);
        });
        box.dataset.built = '1';
    }
    list.forEach(function (s) {
        updateRow(s.name, s.status);
        if ('version' in s) {
            var el = document.querySelector('#svc-' + s.name + ' .svc-ver');
            el.textContent = s.version ? 'v' + s.version : '';
            el.title = s.version ? 'Version of the rnsd that runs now (from its own start-up log line)' : '';
        }
    });
}

function updateRow(name, status) {
    var row = document.getElementById('svc-' + name);
    if (!row) return;
    row.querySelector('.dot').className = 'dot ' + kind(status);
    row.querySelector('.svc-state').textContent = status;
    row.querySelectorAll('button[data-a]').forEach(function (b) {
        var a = b.getAttribute('data-a');
        if (a === 'start') b.disabled = (status === 'active');
        if (a === 'stop')  b.disabled = (status !== 'active');
    });
    var prev = lastStatus[name];   // came back up: reload the panes it feeds
    if (FRAME_OF[name] && prev && prev !== 'active' && status === 'active') reloadFrames(FRAME_OF[name], 4000);
    lastStatus[name] = status;
}

function loadServices() { apiGet('services').then(renderServices).catch(function () {}); }

function svcAction(name, action) {
    updateRow(name, action === 'stop' ? 'deactivating' : 'activating');
    apiPost('service/' + name + '/' + action)
        .then(function (d) { if (!d.ok) alert('Error: ' + d.message); setTimeout(loadServices, 800); })
        .catch(function (e) { alert('Request failed: ' + e); });
}

function sysMsg(t) { document.getElementById('sys-msg').textContent = t; }

function sysAction(what) {
    var q = what === 'reboot' ? 'Restart raspi20?'
        : 'Power OFF raspi20?\n\nIt stays off until its power is cycled.';
    if (!confirm(q)) return;
    apiPost(what).then(function (d) { sysMsg(d.message); }).catch(function (e) { sysMsg('Request failed: ' + e); });
}

function clearAnnounces() {
    if (!confirm('Clear the announce lists?\n\n' +
                 '- chat: the whole Announces list, chat partners too (messages stay saved)\n' +
                 '- map: all nodes (dots) and the Live Announces feed\n\n' +
                 'They build up again as new announces are heard. Messages are kept.')) return;
    sysMsg('Clearing\u2026');
    apiPost('clear-announces').then(function (d) { sysMsg((d.ok ? 'Cleared: ' : 'Partly done: ') + d.message); })
        .catch(function (e) { sysMsg('Request failed: ' + e); });
}

var cd = 5;
setInterval(function () {
    cd--;
    document.getElementById('tick').textContent = 'refresh in ' + cd + 's';
    if (cd <= 0) { cd = 5; loadServices(); if (!radioBusy) loadRadio(); }
}, 1000);
loadServices();

var radio = null, radioBuilt = false, radioDirty = false, radioBusy = false;
function fmtBw(b)  { return (b / 1000) + ' kHz'; }
function fmtSet(r) { return (r.frequency / 1e6).toFixed(3) + ' MHz \u00b7 ' + fmtBw(r.bandwidth) +
                            ' \u00b7 SF' + r.spreadingfactor + ' \u00b7 CR' + r.codingrate; }
function kbps(r)   { var sf = r.spreadingfactor, cr = r.codingrate, bw = r.bandwidth;
                     return (sf * ((4 / cr) / (Math.pow(2, sf) / (bw / 1000))) * 1000 / 1000).toFixed(2) + ' kbps'; }
function same(a, b) { return a && b && a.frequency === b.frequency && a.bandwidth === b.bandwidth &&
                      a.spreadingfactor === b.spreadingfactor && a.codingrate === b.codingrate; }
function opt(sel, v, t) { var o = document.createElement('option'); o.value = v; o.textContent = t; sel.appendChild(o); }
function fieldsValue() {
    return { frequency: Math.round(parseFloat(document.getElementById('r-freq').value) * 1e6),
             bandwidth: parseInt(document.getElementById('r-bw').value, 10),
             spreadingfactor: parseInt(document.getElementById('r-sf').value, 10),
             codingrate: parseInt(document.getElementById('r-cr').value, 10) };
}
function setFields(r) {
    document.getElementById('r-freq').value = (r.frequency / 1e6).toFixed(3);
    document.getElementById('r-bw').value = r.bandwidth;
    document.getElementById('r-sf').value = r.spreadingfactor;
    document.getElementById('r-cr').value = r.codingrate;
    matchPreset();
}
function matchPreset() {
    var v = fieldsValue(), sel = document.getElementById('r-preset'), idx = 'custom';
    radio.presets.forEach(function (p, i) { if (same(p, v)) idx = String(i); });
    sel.value = idx;
}
function radioMsg(text, cls) { var m = document.getElementById('radio-msg'); m.textContent = text; m.className = cls || ''; }
function buildRadio() {
    var p = document.getElementById('r-preset');
    radio.presets.forEach(function (x, i) { opt(p, i, x.name); });
    opt(p, 'custom', 'Custom');
    radio.bandwidths.forEach(function (b) { opt(document.getElementById('r-bw'), b, fmtBw(b)); });
    radio.sfs.forEach(function (x) { opt(document.getElementById('r-sf'), x, x); });
    radio.crs.forEach(function (x) { opt(document.getElementById('r-cr'), x, '4/' + x); });
    p.onchange = function () {
        if (p.value === 'custom') return;
        setFields(radio.presets[parseInt(p.value, 10)]); radioDirty = true;
    };
    ['r-freq', 'r-bw', 'r-sf', 'r-cr'].forEach(function (id) {
        document.getElementById(id).addEventListener('input', function () { radioDirty = true; matchPreset(); });
    });
    radioBuilt = true;
}
function liveState(d) {
    var l = d.live || {};
    if (!l.rnsd) return { cls: 'off', text: 'rnsd stopped' };
    if (l.up !== true) return { cls: 'off', text: 'RNode not up' };
    if (l.bitrate && Math.abs(l.bitrate - d.config_bitrate) > 1) return { cls: 'off', text: 'running settings differ: restart rnsd' };
    return { cls: 'on', text: 'on air' };
}
function showRadio(d) {
    radio = d;
    if (!radioBuilt) buildRadio();
    if (!radioDirty) setFields(d.config);
    var st = liveState(d);
    document.getElementById('radio-now').innerHTML = fmtSet(d.config) + ' \u00b7 ' + kbps(d.config) +
        ' \u00b7 <span class="' + st.cls + '">' + st.text + '</span>';
    var u = document.getElementById('r-undo');
    u.disabled = !d.undo || radioBusy;
    u.title = d.undo ? 'Back to ' + fmtSet(d.undo) : 'Nothing to undo';
    document.getElementById('r-apply').disabled = radioBusy;
}
function loadRadio() {
    return apiGet('radio').then(function (d) { if (d.ok) showRadio(d); return d; }).catch(function () {});
}
function radioCheck(v) {
    var lo = radio.band[0], hi = radio.band[1];
    if (!(v.frequency > 0)) return 'Enter a frequency in MHz.';
    if (v.frequency - v.bandwidth / 2 < lo || v.frequency + v.bandwidth / 2 > hi)
        return 'At ' + fmtBw(v.bandwidth) + ' the centre must be ' + ((lo + v.bandwidth / 2) / 1e6).toFixed(4) +
               ' to ' + ((hi - v.bandwidth / 2) / 1e6).toFixed(4) + ' MHz (869.400\u2013869.650 MHz band).';
    if (same(v, radio.config)) return 'These are the settings already in use.';
    return null;
}
function radioSend(path, body, label) {
    radioBusy = true; showRadio(radio);
    radioMsg(label + ': writing config, restarting rnsd\u2026', 'busy');
    apiPost(path, body).then(function (d) {
            if (!d.ok) { radioBusy = false; radioMsg(d.message, 'err'); loadRadio(); return; }
            radioDirty = false;
            waitUp(d.config, Date.now());
        })
        .catch(function (e) { radioBusy = false; radioMsg('Request failed: ' + e, 'err'); });
}
function waitUp(want, t0) {
    loadRadio().then(function (d) {
        var secs = Math.round((Date.now() - t0) / 1000);
        if (d && d.ok && same(d.config, want) && liveState(d).cls === 'on') {
            radioBusy = false; showRadio(d);
            radioMsg('RNode up on ' + fmtSet(want) + ' (' + kbps(want) + ') after ' + secs + ' s.', 'ok');
            reloadFrames(['rns-frame', 'map-frame'], 3000);   // restarted with rnsd
            loadServices();
            return;
        }
        if (secs >= 60) {
            radioBusy = false; if (d && d.ok) showRadio(d);
            radioMsg('RNode is not up on the new settings after 60 s. Press \u21b6 Undo last to go back.', 'err');
            return;
        }
        radioMsg('Restarting rnsd\u2026 waiting for the RNode (' + secs + ' s)', 'busy');
        setTimeout(function () { waitUp(want, t0); }, 2000);
    });
}
function radioApply() {
    if (!radio || radioBusy) return;
    var v = fieldsValue(), err = radioCheck(v);
    if (err) { radioMsg(err, 'err'); return; }
    if (!confirm('Change the radio to\n\n' + fmtSet(v) + '  (' + kbps(v) + ')\n\n' +
                 'rnsd restarts; chat and map are back in about 30 s.\n' +
                 'raspi20 then only hears nodes on these same settings.')) return;
    radioSend('radio', v, 'Apply');
}
function radioUndo() {
    if (!radio || !radio.undo || radioBusy) return;
    if (!confirm('Go back to\n\n' + fmtSet(radio.undo) + '  (' + kbps(radio.undo) + ')\n\nrnsd restarts.')) return;
    radioSend('radio/undo', null, 'Undo');
}
loadRadio();

// Vertical divider drag
var divider   = document.getElementById('divider');
var leftCol   = document.getElementById('left-col');
var rightCol  = document.getElementById('right-col');
var sdrFrame  = document.getElementById('sdr-frame');
var rnsFrame  = document.getElementById('rns-frame');
var mapFrame  = document.getElementById('map-frame');
var container = document.getElementById('container');
var dragging  = false;
divider.addEventListener('mousedown', function(e) {
    dragging = true;
    sdrFrame.style.pointerEvents = 'none';
    rnsFrame.style.pointerEvents = 'none';
    mapFrame.style.pointerEvents = 'none';
    e.preventDefault();
});
document.addEventListener('mousemove', function(e) {
    if (!dragging) return;
    var rect = container.getBoundingClientRect();
    var pct  = Math.min(80, Math.max(30, ((e.clientX - rect.left) / rect.width) * 100));
    leftCol.style.width   = pct + '%';
    rightCol.style.flex   = 'none';
    rightCol.style.width  = (100 - pct) + '%';
});
document.addEventListener('mouseup', function() {
    if (!dragging) return;
    dragging = false;
    sdrFrame.style.pointerEvents = '';
    rnsFrame.style.pointerEvents = '';
    mapFrame.style.pointerEvents = '';
});

// Horizontal divider drag (SDR / map)
var leftDivider  = document.getElementById('left-divider');
var leftDragging = false;
leftDivider.addEventListener('mousedown', function(e) {
    leftDragging = true;
    sdrFrame.style.pointerEvents = 'none';
    mapFrame.style.pointerEvents = 'none';
    e.preventDefault();
});
document.addEventListener('mousemove', function(e) {
    if (!leftDragging) return;
    var rect = leftCol.getBoundingClientRect();
    var pct  = Math.min(70, Math.max(15, ((e.clientY - rect.top) / rect.height) * 100));
    sdrFrame.style.height = pct + '%';
    mapFrame.style.flex   = 'none';
    mapFrame.style.height = (100 - pct) + '%';
});
document.addEventListener('mouseup', function() {
    if (!leftDragging) return;
    leftDragging = false;
    sdrFrame.style.pointerEvents = '';
    mapFrame.style.pointerEvents = '';
});
</script>
</body>
</html>
"""

async def combined_http_handler(reader: asyncio.StreamReader,
                                 writer: asyncio.StreamWriter):
    try:
        await reader.read(4096)
        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(COMBINED_HTML)}\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode()
        writer.write(header + COMBINED_HTML)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()

# ── Reticulum + LXMF initialisation ──────────────────────────────────────────

def init_rns_lxmf():
    global _router, _local_dest

    log.info("Starting Reticulum...")
    RNS.Reticulum()
    log.info("Reticulum ready")

    RNS.Transport.register_announce_handler(AnnounceHandler())
    log.info("Announce handler registered")

    os.makedirs(STORAGE_PATH, exist_ok=True)
    _router = LXMF.LXMRouter(
        storagepath=STORAGE_PATH,
        autopeer=True,
    )

    identity_path = Path(STORAGE_PATH) / "identity"
    if identity_path.exists():
        identity = RNS.Identity.from_file(str(identity_path))
        log.info("Loaded existing identity")
    else:
        identity = RNS.Identity()
        identity.to_file(str(identity_path))
        log.info("Created new identity")

    _local_dest = _router.register_delivery_identity(
        identity,
        display_name=DISPLAY_NAME,
    )
    _router.register_delivery_callback(lxmf_delivery)

    log.info("LXMF ready — our address: %s", _local_dest.hash.hex())
    log.info("Display name: %s  Announce interval: %ds",
             DISPLAY_NAME, ANNOUNCE_INTERVAL)

# ── Terminal WebSocket handler ────────────────────────────────────────────────

_terminal_active = False

async def terminal_ws_handler(ws):
    global _terminal_active

    if _terminal_active:
        log.info("Terminal WS rejected (session already active): %s", ws.remote_address)
        try:
            await ws.send(
                b"\r\n\x1b[33mTerminal in use elsewhere. "
                b"Multiple connections not supported.\x1b[0m\r\n"
            )
            await ws.close()
        except Exception:
            pass
        return

    _terminal_active = True
    log.info("Terminal WS connected: %s", ws.remote_address)
    loop = asyncio.get_event_loop()

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                struct.pack("HHHH", 24, 80, 0, 0))

    env = {
        "TERM":    "xterm-256color",
        "HOME":    "/home/user",
        "USER":    "user",
        "LOGNAME": "user",
        "SHELL":   "/bin/bash",
        "PATH":    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG":    "en_GB.UTF-8",
    }

    def _setup_child():
        os.setsid()
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

    proc = await asyncio.create_subprocess_exec(
        "/bin/bash", "--login",
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        close_fds=True, env=env, cwd="/home/user",
        preexec_fn=_setup_child,
    )
    os.close(slave_fd)

    flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
    fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    pty_queue: asyncio.Queue = asyncio.Queue()

    def _on_pty_readable():
        try:
            data = os.read(master_fd, 4096)
            if data:
                loop.call_soon_threadsafe(pty_queue.put_nowait, data)
        except OSError:
            loop.call_soon_threadsafe(pty_queue.put_nowait, None)

    loop.add_reader(master_fd, _on_pty_readable)
    stop = asyncio.Event()

    async def _pty_to_ws():
        while not stop.is_set():
            try:
                data = await asyncio.wait_for(pty_queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if data is None:
                break
            try:
                await ws.send(data)
            except Exception:
                break
        stop.set()

    async def _ws_to_pty():
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    try:
                        os.write(master_fd, msg)
                    except OSError:
                        break
                elif isinstance(msg, str):
                    try:
                        ctrl = json.loads(msg)
                        if ctrl.get("type") == "resize":
                            cols = max(1, int(ctrl.get("cols", 80)))
                            rows = max(1, int(ctrl.get("rows", 24)))
                            fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                                        struct.pack("HHHH", rows, cols, 0, 0))
                    except (json.JSONDecodeError, ValueError):
                        pass
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            stop.set()

    try:
        await asyncio.gather(_pty_to_ws(), _ws_to_pty())
    finally:
        _terminal_active = False
        loop.remove_reader(master_fd)
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        await proc.wait()
        log.info("Terminal WS closed: %s", ws.remote_address)

# ── Terminal page (port 8087) ─────────────────────────────────────────────────

TERM_PAGE_HTML = b"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>raspi20 - Terminal</title>
<link rel="stylesheet" href="/xterm.css">
<script src="/xterm.js"></script>
<script src="/addon-fit.js"></script>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { background: #000; width: 100%; height: 100%; overflow: hidden; font-family: monospace; }
#titlebar {
    height: 32px;
    background: #0d0d0d;
    border-bottom: 1px solid #1a1a1a;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 12px;
    flex-shrink: 0;
}
#titlebar span { font-size: 10px; color: #555; text-transform: uppercase; letter-spacing: 0.06em; }
#titlebar span.host { color: #66dd66; font-weight: bold; font-size: 18px; letter-spacing: 1px; text-transform: none; }
#conn-status { font-size: 10px; color: #444; }
#term-container {
    position: absolute;
    top: 32px; left: 0; right: 0; bottom: 0;
    padding: 4px 6px;
}
</style>
</head>
<body>
<div id="titlebar">
    <span><span class="host">raspi20</span> Terminal</span>
    <span id="conn-status">connecting...</span>
</div>
<div id="term-container"></div>
<script>
'use strict';
var wsHost   = window.location.hostname;
var statusEl = document.getElementById('conn-status');

var term = new Terminal({
    cursorBlink: true,
    fontSize:    13,
    fontFamily:  '"DejaVu Sans Mono", "Courier New", monospace',
    theme: { background: '#000000', foreground: '#00ff00', cursor: '#00ff00',
             selectionBackground: '#004400' },
    scrollback: 1000,
});
var fitAddon = new FitAddon.FitAddon();
term.loadAddon(fitAddon);
term.open(document.getElementById('term-container'));
setTimeout(function() { fitAddon.fit(); sendResize(); }, 100);
new ResizeObserver(function() { fitAddon.fit(); sendResize(); })
    .observe(document.getElementById('term-container'));
window.addEventListener('resize', function() { fitAddon.fit(); sendResize(); });

var termWs;
function sendResize() {
    if (termWs && termWs.readyState === WebSocket.OPEN)
        termWs.send(JSON.stringify({type:'resize', cols:term.cols, rows:term.rows}));
}
function connect() {
    termWs = new WebSocket('ws://' + wsHost + ':8085');
    termWs.binaryType = 'arraybuffer';
    termWs.onopen = function() {
        statusEl.textContent = 'connected';
        statusEl.style.color = '#006600';
        sendResize();
    };
    termWs.onclose = function() {
        statusEl.textContent = 'reconnecting...';
        statusEl.style.color = '#664400';
        term.write('[disconnected - reconnecting in 3s]');
        setTimeout(connect, 3000);
    };
    termWs.onerror = function() {
        statusEl.textContent = 'error';
        statusEl.style.color = '#aa3333';
    };
    termWs.onmessage = function(e) {
        if (e.data instanceof ArrayBuffer) term.write(new Uint8Array(e.data));
    };
}
term.onData(function(d) {
    if (termWs && termWs.readyState === WebSocket.OPEN)
        termWs.send(new TextEncoder().encode(d));
});
connect();
</script>
<script>
// Size control: change xterm's font size (zooming the page breaks xterm's
// cell measurements), then refit and tell the server the new cols/rows.
window.PAGEZOOM_APPLY = function(f) {
    term.options.fontSize = Math.round(13 * f);
    fitAddon.fit(); sendResize();
};
</script>
<script src="/textsize.js"></script>
</body>
</html>
"""

async def term_page_handler(reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter):
    try:
        raw = await reader.read(4096)
        path = "/"
        try:
            first_line = raw.split(b"\r\n")[0].decode()
            path = first_line.split(" ")[1].split("?")[0]
        except Exception:
            pass

        if path in STATIC_FILES:
            mime, fpath = STATIC_FILES[path]
            try:
                body = fpath.read_bytes()
            except FileNotFoundError:
                body = b"/* not found */"
            header = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Type: {mime}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Access-Control-Allow-Origin: *\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode()
            writer.write(header + body)
        else:
            header = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(TERM_PAGE_HTML)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode()
            writer.write(header + TERM_PAGE_HTML)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()

# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    global _loop
    _loop = asyncio.get_event_loop()

    db_init()
    db_load_canonical_hashes()

    log.info("╔══════════════════════════════════════════════╗")
    log.info("║  RNS Web Bridge                              ║")
    log.info("╠══════════════════════════════════════════════╣")
    log.info("║  UI:        http://10.42.0.1:%d             ║", HTTP_PORT)
    log.info("║  WebSocket: ws://10.42.0.1:%d               ║", WS_PORT)
    log.info("║  Combined:  http://10.42.0.1:%d             ║", COMBINED_PORT)
    log.info("║  Terminal:  ws://10.42.0.1:%d               ║", TERMINAL_PORT)
    log.info("║  Term page: http://10.42.0.1:%d             ║", TERM_PAGE_PORT)
    log.info("╚══════════════════════════════════════════════╝")

    http_server      = await asyncio.start_server(http_handler,           "0.0.0.0", HTTP_PORT)
    ws_server        = await ws_serve(ws_handler,                         "0.0.0.0", WS_PORT)
    combined_server  = await asyncio.start_server(combined_http_handler,  "0.0.0.0", COMBINED_PORT)
    terminal_server  = await ws_serve(terminal_ws_handler,                "0.0.0.0", TERMINAL_PORT)
    term_page_server = await asyncio.start_server(term_page_handler,      "0.0.0.0", TERM_PAGE_PORT)

    async with http_server, ws_server, combined_server, terminal_server, term_page_server:
        await asyncio.gather(
            http_server.serve_forever(),
            ws_server.wait_closed(),
            combined_server.serve_forever(),
            terminal_server.wait_closed(),
            term_page_server.serve_forever(),
            auto_announce_loop(),
            noise_poll_loop(),
        )

if __name__ == "__main__":
    init_rns_lxmf()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Stopped.")
