#!/usr/bin/env python3
"""
LAN 3D FPS server - Python 3 standard library ONLY (no pip installs).

Two ways to run the exact same game (same game logic, two transports):

  LOCAL mode (no PORT env var) - the original two-port setup:
      python3 server.py
    HTTP on port 8000 (LAN_FPS_HTTP_PORT) serves index.html +
    three.module.js; a separate WebSocket server on port 8765
    (LAN_FPS_WS_PORT) relays players/shots between browsers on the
    same Wi-Fi. (The LAN_FPS_* vars only exist so tests can use
    spare ports; players never need them.)

  CLOUD mode (PORT env var set, e.g. Render/Railway/Heroku inject it):
      PORT=8000 python3 server.py
    ONE port (0.0.0.0:$PORT) serves BOTH the static files AND
    WebSocket upgrades (on "/" and "/ws"). This is what makes free
    cloud hosting work: the platform gives you a single https:// URL
    and browsers connect back over wss:// on 443. See SCHOOL_CLOUD.md.

Both modes: GET /health -> 200 "ok" (used by cloud health checks).

Modes: "normal" (death eliminates you until one player is left alive),
"gungame" (each kill advances your gun ladder and refills grenades to 3,
death does NOT demote you — only being killed by melee drops you one gun,
and gungame melee is a one-tap kill; a final ballistic kill wins the
round) and "sticks" (Sticks & Stones: ballistic/crossbow/
tomahawk/melee scoring, death = instant respawn, first player to 10
points wins the round, per-life ammo pools ballistic 3 / crossbow 4 /
tomahawk 1 enforced on projectile spawns). Maps: "depot" (the original),
"canyon" and "town", each with its own spawns, occluders and 3 heal
points (+50 HP medkits, unavailable for 20s after use). Win streaks /
XP / level are saved per player name to progress.json (next to this
file; PROGRESS_FILE env var overrides the path).

The server is authoritative for ALL damage numbers (clients only
report "I hit player X with weapon Y at distance Z"):
  pistol 25/hit, smg 15, assault 25, marksman 35, lmg 10, sniper 75/hit,
  shotgun per-pellet falloff, ballistic/crossbow/tomahawk 100 (one-tap),
  launcher explosions 100->10 (r=7.0), thrown grenades 70->10 (r=6.0),
  melee 50 (one-tap kill in gungame). Hitscan headshots (client
  `headshot:true`, or per-pellet `pelletHeads` for shotgun) deal x1.5.
  Ballistic/crossbow/tomahawk detonations deal their full 100 within
  0.8m (no falloff). In normal mode assault needs 1 win, lmg 3 wins and
  launcher a streak of 5 (unlocks, see weapon_allowed); thrown grenades
  are allowed in every mode (max 3, refilled on respawn and on each kill
  in gungame). Hits/explosions/melee are also rejected when a wall between
  the stored positions blocks line-of-sight (the active map's
  OCCLUDERS). Weapon use is validated against the current mode at
  hit/projectile/explode time (see weapon_allowed).
"""

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants (easy to tweak)
# ---------------------------------------------------------------------------
# --- Mode selection ----------------------------------------------------------
# CLOUD mode: if the platform injects PORT (Render/Railway/Heroku all do),
# EVERYTHING (static files + WebSocket) runs on that single port.
# LOCAL mode: no PORT -> the original two ports, unchanged behaviour.
CLOUD_PORT = os.environ.get("PORT", "").strip()
CLOUD_MODE = bool(CLOUD_PORT)
if CLOUD_MODE:
    HTTP_PORT = int(CLOUD_PORT)
    WS_PORT = HTTP_PORT          # unused in cloud mode (same socket)
else:
    HTTP_PORT = int(os.environ.get("LAN_FPS_HTTP_PORT", "8000"))
    WS_PORT = int(os.environ.get("LAN_FPS_WS_PORT", "8765"))
SNAPSHOT_INTERVAL = 0.05     # 1/20 second = 20 player snapshots per second

# --- Weapons: the SERVER owns every damage number below ---------------------
# A client that lies about damage is simply ignored; it can only say
# "my pistol hit player 3", and the server looks the damage up here.
WEAPON_DAMAGE = {
    "pistol": 25, "sniper": 75, "melee": 50,
    "smg": 15, "assault": 25, "marksman": 35, "lmg": 10,
    "ballistic": 100, "crossbow": 100, "tomahawk": 100,
}
# Direct-hit kinds: on detonation they deal their FULL damage to any
# victim within radius (no falloff / minimum-10 floor like launcher).
DIRECT_KINDS = {"ballistic", "crossbow", "tomahawk"}
NORMAL_LOADOUT = ["pistol", "shotgun", "sniper", "launcher",
                  "smg", "assault", "marksman", "lmg"]
STICKS_LOADOUT = ["ballistic", "crossbow", "tomahawk"]
STICKS = STICKS_LOADOUT
try:
    STICKS_ROUND_SECONDS = max(1.0, float(os.environ.get("LAN_FPS_STICKS_SECONDS", "60")))
except ValueError:
    STICKS_ROUND_SECONDS = 60.0
# sticks: timed round (60s); most round-kills at the buzzer wins.
# Per-life sticks ammo pools (server-enforced on projectile spawn in
# sticks mode only; refilled on respawn and on every round reset).
STICKS_AMMO_MAX = {"ballistic": 3, "crossbow": 4, "tomahawk": 1}
STICKS_MIN_INTERVAL = {"ballistic": 0.5, "crossbow": 1.0}  # tomahawk: pool only
GUNGAME_LADDER = ["pistol", "smg", "shotgun", "assault", "marksman",
                  "sniper", "launcher", "crossbow", "ballistic"]
WEAPONS = list(NORMAL_LOADOUT)  # normal-mode weapons (keys/wheel cycle)
ALL_WEAPONS = set(NORMAL_LOADOUT) | set(STICKS_LOADOUT) | set(GUNGAME_LADDER) | {"melee", "thrown", "launcher"}
# Weapons a "weapon" switch message may name (union of every loadout);
# the authoritative mode check happens at hit/projectile/explode time.
SWITCHABLE_WEAPONS = set(NORMAL_LOADOUT) | set(STICKS_LOADOUT)
HITSCAN_WEAPONS = (set(WEAPON_DAMAGE) - {"melee"}) | {"shotgun"}
MODES = {"normal", "gungame", "sticks"}
MAP_NAMES = {"depot", "canyon", "town"}
# Basic rate limiting: minimum seconds between accepted hits per weapon
# per player (about half the client's own fire interval - generous on
# purpose, this just stops impossible spam, it is not anti-cheat armour).
MIN_HIT_INTERVAL = {
    "pistol": 0.125, "shotgun": 0.45, "sniper": 0.7, "melee": 0.5,  # melee: max 2 hits/sec
    "smg": 0.04, "assault": 0.07, "marksman": 0.25, "lmg": 0.055,
    "ballistic": 0.4, "crossbow": 0.7, "tomahawk": 0.55,
}
MAX_HIT_RANGE = {   # metres (client-claimed distance) — effectively unlimited
    "pistol": 10000, "sniper": 10000, "smg": 10000, "assault": 10000,
    "marksman": 10000, "lmg": 10000, "crossbow": 10000, "ballistic": 10000,
    "tomahawk": 10000,
}
SHOTGUN_MAX_RANGE = 10000                          # pellets claimed further are dropped
MAX_GRENADES = 3             # thrown grenades per life; respawn refills to 3
EXPLOSION_RADII = {"launcher": 7.0, "thrown": 6.0,
                   "ballistic": 1.6, "crossbow": 1.6, "tomahawk": 1.6}
EXPLOSION_MAX_DAMAGE = {"launcher": 100, "thrown": 70, "ballistic": 100,
                        "crossbow": 100, "tomahawk": 100}
MELEE_RANGE = 2.8            # metres between stored positions, server-checked


def shotgun_pellet_damage(distance):
    """One shotgun pellet by distance: <=4m:13, <=10m:8, <=20m:4, else 2."""
    if distance <= 4:
        return 13
    if distance <= 10:
        return 8
    if distance <= 20:
        return 4
    return 2


def explosion_damage(distance, max_damage, radius=7.0):
    """Launcher/thrown falloff: max_damage at centre -> 10 at the edge of
    `radius` (7.0m launcher / 6.0m thrown), linearly, 0 outside. Int.
    (Direct kinds ballistic/crossbow/tomahawk skip this - see explode.)"""
    if distance > radius:
        return 0
    falloff = max_damage + (10 - max_damage) * (distance / radius)
    return max(0, int(round(falloff)))


# --- Line-of-sight occluders ---------------------------------------------------
# AABB boxes (minX, maxX, minZ, maxZ, minY, maxY) transcribed from the map
# colliders in index.html (addBox/wallX/wallZ/stairs/loops, extracted by
# script): warehouse + house walls/partitions, roof/floor slabs, pillars,
# stairs, crates and low walls. Omitted on purpose: the 4 boundary walls
# at +/-30.5 (players can never legitimately be beyond them, and a shot
# between two in-arena players never crosses them).
OCCLUDERS = [
    (-21,-16,-21.25,-20.75,0,3.5), (-14,-9,-21.25,-20.75,0,3.5), (-21,-12,-11.25,-10.75,0,3.5),
    (-10,-9,-11.25,-10.75,0,3.5), (-21.25,-20.75,-21,-17,0,3.5), (-21.25,-20.75,-15,-11,0,3.5),
    (-9.25,-8.75,-21,-11,0,3.5), (-17,-13,-15.25,-14.75,0,3.5), (10,13,10.75,11.25,0,3.2),
    (15,21,10.75,11.25,0,3.2), (10,17,22.75,23.25,0,3.2), (19,21,22.75,23.25,0,3.2),
    (9.75,10.25,11,16,0,3.2), (9.75,10.25,18,23,0,3.2), (20.75,21.25,11,23,0,3.2),
    (10,14,16.75,17.25,0,3.2), (16,18,16.75,17.25,0,3.2), (6.5,7.5,13.5,14.5,0,1),
    (-7.5,-6.5,14.5,15.5,0,1), (6.5,7.5,-15.5,-14.5,0,1), (-15.5,-14.5,-2.5,-1.5,0,1),
    (14.5,15.5,1.5,2.5,0,1), (1.5,2.5,-7.5,-6.5,0,1), (-2.5,-1.5,6.5,7.5,0,1),
    (-24.5,-23.5,7.5,8.5,0,1), (23.5,24.5,-8.5,-7.5,0,1), (7.5,8.5,23.5,24.5,0,1),
    (-7.5,-6.5,-14.5,-13.5,0,1), (-8.5,-7.5,-24.5,-23.5,0,1),
    (-20.5,-18.3,-12.97,-12.03,0,0.5), (-20.5,-18.3,-13.88,-12.93,0,1), (-20.5,-18.3,-14.78,-13.83,0,1.5),
    (-20.5,-18.3,-15.67,-14.72,0,2), (-20.5,-18.3,-16.58,-15.63,0,2.5), (-20.5,-18.3,-17.48,-16.52,0,3),
    (-20.5,-18.3,-18.38,-17.42,0,3.5), (18.7,20.5,21.02,21.98,0,0.5), (18.7,20.5,20.12,21.08,0,1),
    (18.7,20.5,19.22,20.18,0,1.5), (18.7,20.5,18.32,19.28,0,2), (18.7,20.5,17.42,18.38,0,2.5),
    (18.7,20.5,16.52,17.48,0,3), (-3,3,-3,3,0,0.5), (-2,-1,-1.5,-0.5,0.5,1.5),
    (1,2,0.5,1.5,0.5,1.5), (3.7,4.7,-0.5,0.5,0,1), (-4.7,-3.7,1.5,2.5,0,1),
    (-14,-10,-5.4,-4.6,0,1), (10,14,4.6,5.4,0,1), (-5.4,-4.6,10,14,0,1),
    (4.6,5.4,-22,-18,0,1), (19,21,-19,-17,0,2), (-21,-19,17,19,0,2),
    (-16.4,-15.6,-18.4,-17.6,0,3.3), (-12.4,-11.6,-18.4,-17.6,0,3.3), (-11.5,-10.5,-13,-12,0,1),
    (-19,-18,-13.5,-12.5,0,1), (-18.2,-8.8,-21.2,-10.8,3.1,3.5), (-17.5,-8.5,-20.8,-20.4,3.5,4.5),
    (-9.6,-9.2,-20.5,-11.5,3.5,4.5), (-12.5,-11.5,-19.5,-18.5,3.5,4.5), (9.8,18.6,10.8,17.6,2.6,3),
    (10,15,17.22,17.57,3,4), (14.5,15.5,12.5,13.5,3,4), (11.5,12.5,19.5,20.5,0,1),
    (19,20,12,13,3,4),
]


def segment_blocked(a, b, occluders=None):
    """True if segment a->b passes through any occluder box (slab method).
    Only the middle of the segment counts (t in [0.03, 0.97]) so endpoints
    resting against a wall don't false-positive, and boxes are shrunk by
    0.02 so standing exactly on a floor top never blocks your own shot.
    `occluders` defaults to the active map's boxes; tuples keep the
    (minX, maxX, minZ, maxZ, minY, maxY) order used by OCCLUDERS."""
    if occluders is None:
        occluders = MAPS.get(room_map, MAPS["depot"])["occluders"]
    t_lo, t_hi = 0.03, 0.97
    for (min_x, max_x, min_z, max_z, min_y, max_y) in occluders:
        # NOTE occluder tuples are (x, z, y) ordered; segment points are
        # (x, y, z) ordered - bounds below follow the POINT's axis order.
        bounds = ((min_x + 0.02, max_x - 0.02), (min_y + 0.02, max_y - 0.02),
                  (min_z + 0.02, max_z - 0.02))
        t0, t1, clear = t_lo, t_hi, True
        for axis in range(3):
            origin, direction = a[axis], b[axis] - a[axis]
            lo, hi = bounds[axis]
            if abs(direction) < 1e-9:
                if origin < lo or origin > hi:
                    clear = False
                    break
                continue
            ta = (lo - origin) / direction
            tb = (hi - origin) / direction
            if ta > tb:
                ta, tb = tb, ta
            t0, t1 = max(t0, ta), min(t1, tb)
            if t0 > t1:
                clear = False
                break
        if clear and t0 <= t1:
            return True
    return False


def eye_pos(p):
    """A player's eye = stored feet position + 1.6m (1.15m crouched)."""
    eye = 1.15 if p.get("crouch") else 1.6
    return [p["pos"][0], p["pos"][1] + eye, p["pos"][2]]
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # magic string from RFC 6455

HERE = Path(__file__).resolve().parent  # the folder this file lives in

# ---------------------------------------------------------------------------
# Persistence: save progress to player name (progress.json beside server.py).
# The PROGRESS_FILE env var overrides the location (tests use a temp file).
# NOTE: Render's free-tier filesystem is ephemeral, so progress may reset
# on redeploy there; a local run (or PROGRESS_FILE on a persistent disk)
# keeps it between restarts. Writes are atomic (temp file + os.replace)
# and a corrupt/missing file simply means "start empty" - never a crash.
# ---------------------------------------------------------------------------
PROGRESS_FILE = Path(
    os.environ.get("PROGRESS_FILE")
    or os.environ.get("LAN_FPS_PROGRESS_FILE")
    or (HERE / "progress.json")
).expanduser()
progress_lock = threading.Lock()
_profiles = {}   # normalized name -> profile dict (guarded by progress_lock)


def normalize_name(name):
    """Profile key: strip, lower-case, collapse internal whitespace."""
    return " ".join(str(name or "").strip().lower().split())


def level_from_xp(xp):
    try:
        xp = int(xp)
    except (TypeError, ValueError):
        return 1
    return max(1, xp // 200 + 1)


def _profile_int(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _sanitize_profile(display_name, data):
    if not isinstance(data, dict):
        data = {}
    xp = _profile_int(data.get("xp"))
    raw_nuke = data.get("nuke") if isinstance(data.get("nuke"), dict) else {}
    return {
        "name": str(data.get("name") or display_name or "Player"),
        "wins": _profile_int(data.get("wins")),
        "kills": _profile_int(data.get("kills")),
        "deaths": _profile_int(data.get("deaths")),
        "streak": _profile_int(data.get("streak")),
        "bestStreak": _profile_int(data.get("bestStreak")),
        "xp": xp,
        "level": level_from_xp(xp),
        # Secret nuke per mode: earned at a 10-multiple win streak in
        # that mode, kept until used. Missing/corrupt -> all False.
        "nuke": {m: raw_nuke.get(m) is True for m in ("normal", "gungame", "sticks")},
    }


def _load_profiles():
    """Load progress.json into _profiles. Corrupt/missing -> empty."""
    global _profiles
    loaded = {}
    try:
        raw = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            source = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else raw
            for key, data in source.items():
                if not isinstance(data, dict):
                    continue
                norm = normalize_name(data.get("name") or key)
                if not norm:
                    continue
                loaded[norm] = _sanitize_profile(data.get("name") or key, data)
    except Exception:
        loaded = {}
    _profiles = loaded
    return loaded


def _write_profiles_locked():
    """Write _profiles to PROGRESS_FILE. Caller holds progress_lock."""
    try:
        PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PROGRESS_FILE.with_name(PROGRESS_FILE.name + ".tmp")
        tmp.write_text(json.dumps({"profiles": _profiles}, indent=2, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, PROGRESS_FILE)
    except Exception:
        pass  # disk trouble must never take the game down


def load_profile_for_name(name):
    """Return a copy of the saved profile for `name` (creating a fresh
    one on first sight). Level is always recomputed from XP."""
    display = str(name or "Player")
    key = normalize_name(display) or "player"
    with progress_lock:
        prof = _profiles.get(key)
        if prof is None:
            prof = _sanitize_profile(display, {})
            _profiles[key] = prof
            _write_profiles_locked()
        else:
            prof = _sanitize_profile(prof.get("name") or display, prof)
            _profiles[key] = prof
        return dict(prof)


def profile_snapshot_from_player(p):
    xp = _profile_int(p.get("xp", 0))
    raw_nuke = p.get("nuke") if isinstance(p.get("nuke"), dict) else {}
    return {
        "name": p.get("name", "Player"),
        "wins": _profile_int(p.get("wins", 0)),
        "kills": _profile_int(p.get("kills", 0)),
        "deaths": _profile_int(p.get("deaths", 0)),
        "streak": _profile_int(p.get("streak", 0)),
        "bestStreak": _profile_int(p.get("bestStreak", 0)),
        "xp": xp,
        "level": level_from_xp(xp),
        "nuke": {m: bool(raw_nuke.get(m)) for m in ("normal", "gungame", "sticks")},
    }


def persist_player(p):
    """Save one player dict's progress fields under its normalized name."""
    if not isinstance(p, dict):
        return
    snap = profile_snapshot_from_player(p)
    key = p.get("_profileKey") or normalize_name(snap["name"])   # admin saves under the typed name
    if not key:
        return
    with progress_lock:
        _profiles[key] = snap
        _write_profiles_locked()


_load_profiles()

# ---------------------------------------------------------------------------
# Room settings: whitelist + join PIN (whitelist.json beside server.py,
# LAN_FPS_WHITELIST_FILE env var overrides). Loaded into memory at start;
# corrupt/missing file -> defaults. Saved atomically on change only.
# The PIN code itself is never exposed in status/state snapshots.
# ---------------------------------------------------------------------------
WHITELIST_FILE = Path(
    os.environ.get("LAN_FPS_WHITELIST_FILE") or (HERE / "whitelist.json")
).expanduser()
settings_lock = threading.Lock()
_settings = {"whitelistEnabled": False, "whitelist": [],
             "pinEnabled": False, "pinCode": "0000"}


def _sanitize_settings(data):
    if not isinstance(data, dict):
        data = {}
    wl = data.get("whitelist") if isinstance(data.get("whitelist"), list) else []
    normalized, seen = [], set()
    for entry in wl:
        key = normalize_name(entry)
        if key and key not in seen:
            seen.add(key)
            normalized.append(key)
    pin = str(data.get("pinCode") or "0000")[:32] or "0000"
    return {
        "whitelistEnabled": bool(data.get("whitelistEnabled")),
        "whitelist": normalized,
        "pinEnabled": bool(data.get("pinEnabled")),
        "pinCode": pin,
    }


def _load_settings():
    global _settings
    try:
        raw = json.loads(WHITELIST_FILE.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    _settings = _sanitize_settings(raw)
    return _settings


def _save_settings_locked():
    """Write _settings to WHITELIST_FILE. Caller holds settings_lock."""
    try:
        WHITELIST_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = WHITELIST_FILE.with_name(WHITELIST_FILE.name + ".tmp")
        tmp.write_text(json.dumps(_settings, indent=2, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, WHITELIST_FILE)
    except Exception:
        pass  # disk trouble must never take the game down


def settings_snapshot():
    """Copy of the live settings (safe to call under `lock`)."""
    with settings_lock:
        return {"whitelistEnabled": bool(_settings["whitelistEnabled"]),
                "whitelist": list(_settings["whitelist"]),
                "pinEnabled": bool(_settings["pinEnabled"]),
                "pinCode": str(_settings["pinCode"])}


_load_settings()

# Spawn points around the edges of the 60x60 arena (x, y=ground, z).
SPAWNS = [
    [-25, 0, -25], [25, 0, -25], [-25, 0, 25], [25, 0, 25],
    [0, 0, -27], [0, 0, 27], [-27, 0, 0], [27, 0, 0],
]

# Per-map data: spawn points (x, y=ground, z), heal points (x, y=visual
# centre, z) and occluders in the same (minX, maxX, minZ, maxZ, minY, maxY)
# tuple order as OCCLUDERS above (segment_blocked is reused unchanged).
MAPS = {
    "depot": {
        "spawns": SPAWNS,
        "heals": [[0, 1.5, 0], [-24, 0.5, 18], [24, 0.5, -18]],
        "occluders": OCCLUDERS,
    },
    "canyon": {
        "spawns": [[-26, 0.5, 24], [26, 0.5, 24], [-26, 0.5, -24],
                   [26, 0.5, -24], [0, 0.5, 26], [0, 0.5, -26]],
        "heals": [[-15, 2.5, -18], [18, 3.8, -14], [0, 0.5, 10]],
        "occluders": [
            [-25, -5, -23, -13, 0, 2],
            [14, 22, -18, -10, 2.8, 3.4],
            [14.5, 15.5, -17.5, -10.5, 0, 3], [20.5, 21.5, -17.5, -10.5, 0, 3],
            [-2, 2, 8, 12, 0, 4], [-22, -18, 10, 14, 0, 5], [19, 22, 6, 12, 0, 3.5],
            [-25, -19, 14, 20, 0, 2.5],
            [8, 20, -2, -1.4, 0, 3],
        ],
    },
    "town": {
        "spawns": [[0, 0.5, 26], [0, 0.5, -26], [-26, 0.5, 0],
                   [26, 0.5, 0], [-20, 0.5, 22], [20, 0.5, -22]],
        "heals": [[0, 0.5, 0], [-19, 0.5, -19], [19, 0.5, 19]],
        "occluders": [
            # NW building walls
            [-24, -23.4, -24, -14, 0, 3], [-24, -14, -24, -23.4, 0, 3],
            [-14.6, -14, -24, -14, 0, 3], [-24, -19, -14.6, -14, 0, 3],
            [-16, -14, -14.6, -14, 0, 3],
            # SE building, mirrored (every segment has min < max)
            [23.4, 24, -14, 24, 0, 3], [14, 24, 23.4, 24, 0, 3],
            [14, 14.6, -14, 24, 0, 3], [14, 19, -14.6, -14, 0, 3],
            [14, 16, -14.6, -14, 0, 3],
            # market stalls
            [-3, 3, -8, -5, 0, 1.2], [6, 10, 8, 11, 0, 1.2], [-11, -7, 6, 9, 0, 2],
        ],
    },
}

# --- Map scale 1.5x (XZ only, heights unchanged) ------------------------------
# The client scales its addBox/heal/spawn coords identically, so the
# arena is now 90x90. Applied once here so every spawns/heals/occluders
# consumer (next_spawn, heal lookup, segment_blocked) sees scaled data.
MAP_SCALE = 1.5
for _map in MAPS.values():
    _map["spawns"] = [[p[0] * MAP_SCALE, p[1], p[2] * MAP_SCALE]
                      for p in _map["spawns"]]
    _map["heals"] = [[p[0] * MAP_SCALE, p[1], p[2] * MAP_SCALE]
                     for p in _map["heals"]]
    _map["occluders"] = [[o[0] * MAP_SCALE, o[1] * MAP_SCALE,
                          o[2] * MAP_SCALE, o[3] * MAP_SCALE, o[4], o[5]]
                         for o in _map["occluders"]]
del _map

# ---------------------------------------------------------------------------
# Shared game state
# ---------------------------------------------------------------------------
# players: { player_id: {"name", "pos", "yaw", "pitch", "hp", "alive",
#                        "kills", "deaths"} }
# clients: { player_id: WebSocketClient }  - used to send messages to them
# One lock guards both dicts because several threads touch them.
lock = threading.Lock()
players = {}
clients = {}
next_id = 1        # ids go 1, 2, 3, ... and are never reused
spawn_index = 0    # cycles through the active map's spawns

# --- Room / round state (all guarded by `lock`) ----------------------------
room_mode = "normal"
room_map = "depot"
round_state = "playing"        # "playing" | "roundEnd"
round_winner_id = None
round_winner_name = None
round_num = 1
round_participants = set()     # player ids taking part in the current round
round_started_with = 0         # how many participants the round started with
round_generation = 0           # bumped on every reset; invalidates old timers
heal_until = [0.0, 0.0, 0.0]   # per active-map heal point: monotonic time it returns
_round_reset_timer = None
_sticks_timer = None
_sticks_deadline = None   # monotonic time the sticks round ends


def next_spawn():
    """Return the next spawn point of the ACTIVE map (caller holds `lock`)."""
    global spawn_index
    spawns = MAPS.get(room_map, MAPS["depot"])["spawns"]
    pos = spawns[spawn_index % len(spawns)]
    spawn_index += 1
    return list(pos)


def active_map():
    return MAPS.get(room_map, MAPS["depot"])


def heal_availability_locked():
    """Bool per active-map heal point (caller holds `lock`; time-cheap)."""
    now = time.monotonic()
    return [heal_until[i] <= now if i < len(heal_until) else True
            for i in range(len(active_map()["heals"]))]


def _gun_index(p):
    try:
        idx = int(p.get("gunIndex", 0))
    except (TypeError, ValueError, AttributeError):
        idx = 0
    return max(0, min(idx, len(GUNGAME_LADDER) - 1))


def reset_sticks_ammo(p):
    """Refill a player's per-life sticks pools + shot stamps (caller
    holds `lock`; used at join, respawn and round reset)."""
    p["sticksAmmo"] = dict(STICKS_AMMO_MAX)
    p["_sticks_last_shot"] = {}


def default_weapon_for_player(p):
    """The gun model a fresh/respawned player should hold in this mode."""
    if room_mode == "sticks":
        return "ballistic"
    if room_mode == "gungame":
        return GUNGAME_LADDER[_gun_index(p)]
    return "pistol"


def weapon_allowed(p, weapon):
    """Mode validation, enforced at hit/projectile/explode time.
    normal: NORMAL_LOADOUT (+melee), plus normal-mode UNLOCKS
    (assault needs streak>=1, lmg streak>=3, launcher streak>=5 - gungame
    ladder and sticks bypass the unlocks entirely);
    gungame: current ladder gun (+melee); sticks: STICKS_LOADOUT (+melee).
    Rejection happens before damage/rate-limit, so no slot is consumed."""
    if weapon == "melee":
        return True
    if room_mode == "gungame":
        return weapon == GUNGAME_LADDER[_gun_index(p)]
    if room_mode == "sticks":
        return weapon in STICKS_LOADOUT
    if weapon not in NORMAL_LOADOUT:
        return False
    if weapon == "assault":
        return _profile_int(p.get("streak", 0)) >= 1
    if weapon == "lmg":
        return _profile_int(p.get("streak", 0)) >= 3
    if weapon == "launcher":
        return _profile_int(p.get("streak", 0)) >= 5
    return True


def players_snapshot():
    """Copy the player list into a JSON-friendly list (caller holds lock)."""
    out = []
    for pid, p in players.items():
        out.append({
            "id": pid,
            "name": p["name"],
            "pos": list(p["pos"]),
            "yaw": p["yaw"],
            "pitch": p["pitch"],
            "hp": p["hp"],
            "alive": p["alive"],
            "kills": p.get("kills", 0),
            "deaths": p.get("deaths", 0),
            "score": p.get("score", 0),
            "gunIndex": p.get("gunIndex", 0),
            "wins": p.get("wins", 0),
            "streak": p.get("streak", 0),
            "bestStreak": p.get("bestStreak", 0),
            "xp": p.get("xp", 0),
            "level": p.get("level", level_from_xp(p.get("xp", 0))),
            "crouch": bool(p.get("crouch", False)),
            "sliding": bool(p.get("sliding", False)),
            "admin": bool(p.get("admin", False)),
            "nuke": {m: bool((p.get("nuke") or {}).get(m))
                     for m in ("normal", "gungame", "sticks")},
            "nukeReady": bool((p.get("nuke") or {}).get(room_mode)),
            "weapon": p.get("weapon", "pistol"),      # so remote gun models change
            "grenades": p.get("grenades", MAX_GRENADES),
            "sticksAmmo": dict(p.get("sticksAmmo") or STICKS_AMMO_MAX),
            "roundKills": p.get("roundKills", 0),
        })
    return out


def _state_msg_locked():
    """The 20 Hz "players" broadcast with room/round fields on top
    (caller holds `lock`). Heal availability is a cheap time check."""
    _set = settings_snapshot()   # gate flags only - never the PIN code
    return {
        "type": "players",
        "players": players_snapshot(),
        "mode": room_mode,
        "map": room_map,
        "roundState": round_state,
        "winnerId": round_winner_id,
        "winnerName": round_winner_name,
        "aliveCount": sum(1 for p in players.values() if p.get("alive")),
        "roundNum": round_num,
        "whitelistEnabled": _set["whitelistEnabled"],
        "pinEnabled": _set["pinEnabled"],
        "heals": heal_availability_locked(),
        "roundTimeLeft": (max(0, int(round(_sticks_deadline - time.monotonic()))) if (room_mode == "sticks" and _sticks_deadline is not None and round_state == "playing") else None),
    }


def _reset_round_locked():
    """Start a fresh round on the current mode/map (caller holds `lock`):
    everyone connected respawns alive at active-map spawns, scores /
    gunIndex reset, heals available again, winner cleared, roundNum++.
    Returns (state_msg, roundStart_event, welcomes) to send/broadcast
    after the lock is released; welcomes are (client, welcome_dict)."""
    global round_state, round_winner_id, round_winner_name, round_num
    global round_participants, round_started_with, round_generation
    global heal_until, _round_reset_timer
    round_generation += 1
    if _round_reset_timer is not None:
        try:
            _round_reset_timer.cancel()
        except Exception:
            pass
        _round_reset_timer = None
    round_num += 1
    round_state = "playing"
    round_winner_id = None
    round_winner_name = None
    heal_until = [0.0] * len(active_map()["heals"])
    round_participants = set(players.keys())
    round_started_with = len(round_participants)
    welcomes = []
    for pid, p in players.items():
        spawn = next_spawn()
        p["pos"] = list(spawn)
        p["hp"] = 100
        p["alive"] = True
        p["grenades"] = MAX_GRENADES
        p["crouch"] = False
        p["sliding"] = False
        p["score"] = 0
        p["roundKills"] = 0
        p["gunIndex"] = 0
        reset_sticks_ammo(p)
        p["weapon"] = default_weapon_for_player(p)
        welcomes.append((clients.get(pid), {
            "type": "welcome", "id": pid, "spawn": list(spawn),
            "mode": room_mode, "map": room_map,
            "myProfile": profile_snapshot_from_player(p),
        }))
    _schedule_sticks_locked()
    event = {"type": "event", "event": "roundStart", "mode": room_mode,
             "map": room_map, "round": round_num}
    return _state_msg_locked(), event, welcomes


def _send_round_reset(state_msg, round_event, welcomes):
    """Deliver a round reset. CALLER MUST NOT hold `lock`."""
    for client_, welcome in welcomes:
        if client_ is not None:
            client_.send_json(welcome)
    broadcast(round_event)
    broadcast(state_msg)


def _delayed_round_reset(generation):
    """Timer callback: reset only if this roundEnd is still the latest
    (a setMode/setMap in the meantime bumps the generation)."""
    with lock:
        if generation != round_generation or round_state != "roundEnd":
            return
        state_msg, round_event, welcomes = _reset_round_locked()
    _send_round_reset(state_msg, round_event, welcomes)


def _schedule_sticks_locked():
    """(Re)start the sticks round timer. Caller holds `lock`."""
    global _sticks_deadline, _sticks_timer
    if _sticks_timer is not None:
        try:
            _sticks_timer.cancel()
        except Exception:
            pass
        _sticks_timer = None
    if room_mode != "sticks":
        _sticks_deadline = None
        return
    _sticks_deadline = time.monotonic() + STICKS_ROUND_SECONDS
    t = threading.Timer(STICKS_ROUND_SECONDS, _sticks_timeout, args=(round_generation,))
    t.daemon = True
    _sticks_timer = t
    t.start()


def _sticks_timeout(generation):
    """Sticks buzzer: most round-kills wins (tie at the top = draw)."""
    with lock:
        if generation != round_generation or room_mode != "sticks" or round_state != "playing":
            return
        connected = [pid for pid in round_participants if pid in players]
        if not connected:
            return
        best = max(players[pid].get("roundKills", 0) for pid in connected)
        leaders = [pid for pid in connected if players[pid].get("roundKills", 0) == best]
        ev = _trigger_round_end_locked(leaders[0] if len(leaders) == 1 else None)
    if ev is not None:
        broadcast(ev)


def _trigger_round_end_locked(winner_id, nuke=False):
    """End the round (caller holds `lock`): credit the winner (wins,
    streak, bestStreak, +100 XP, saved) and schedule the 3s reset.
    A win taking the winner's streak to a multiple of 10 grants the
    secret NUKE for this mode (flagged "nukeGrant" on the returned
    event, which callers broadcast outside the lock - never broadcast
    from in here). `nuke=True` marks an event caused by using a nuke.
    Returns the roundEnd event dict, or None if already ended."""
    global round_state, round_winner_id, round_winner_name, _round_reset_timer
    if round_state != "playing":
        return None
    round_state = "roundEnd"
    round_winner_id = winner_id
    round_winner_name = None
    streak = 0
    nuke_granted = False
    if winner_id is not None:
        winner = players.get(winner_id)
        if winner is not None:
            round_winner_name = winner.get("name")
            winner["wins"] = winner.get("wins", 0) + 1
            winner["streak"] = winner.get("streak", 0) + 1
            winner["bestStreak"] = max(winner.get("bestStreak", 0), winner["streak"])
            winner["xp"] = winner.get("xp", 0) + 100
            winner["level"] = level_from_xp(winner["xp"])
            streak = winner["streak"]
            if streak >= 10 and streak % 10 == 0:
                granted = winner.get("nuke") if isinstance(winner.get("nuke"), dict) else {}
                winner["nuke"] = {m: bool(granted.get(m))
                                  for m in ("normal", "gungame", "sticks")}
                if not winner["nuke"].get(room_mode):
                    winner["nuke"][room_mode] = True
                    nuke_granted = True
            persist_player(winner)
    timer = threading.Timer(3.0, _delayed_round_reset, args=(round_generation,))
    timer.daemon = True
    _round_reset_timer = timer
    timer.start()
    event = {"type": "event", "event": "roundEnd", "winnerId": winner_id,
             "winnerName": round_winner_name, "mode": room_mode, "streak": streak}
    if nuke:
        event["nuke"] = True
    if nuke_granted:
        event["nukeGrant"] = True
    return event


def _maybe_round_end_locked(gungame_winner_id=None):
    """Check the round-win conditions (caller holds `lock`).
    gungame: explicit winner from the final-ballistic kill.
    sticks: FIRST TO STICKS_WIN_SCORE points among connected
    participants (alive counts are irrelevant - death is instant
    respawn there); the gungame_winner_id argument is ignored.
    normal: last player alive standing when someone dies."""
    if round_state != "playing":
        return None
    if room_mode == "gungame":
        if gungame_winner_id is None:
            return None
        return _trigger_round_end_locked(gungame_winner_id)
    if room_mode == "sticks":
        return None  # timed round: _sticks_timeout decides on round-kills
    if room_mode != "normal":
        return None
    connected = [pid for pid in round_participants if pid in players]
    if not connected:
        return None
    alive = [pid for pid in connected if players[pid].get("alive")]
    if len(alive) == 0:
        # Everyone's dead (incl. solo self-kill): reset the round so nobody
        # is stuck spectating with no opponent alive.
        return _trigger_round_end_locked(None)
    if len(connected) >= 2 and len(alive) == 1:
        return _trigger_round_end_locked(alive[0])
    return None


def _maybe_disconnect_win_locked():
    """After a disconnect (caller holds `lock`): NORMAL mode only (sticks
    has no elimination; its win is first-to-10). If the round started
    with >=2 participants and exactly one alive participant remains,
    that survivor wins the round."""
    if round_state != "playing" or room_mode != "normal":
        return None
    if round_started_with < 2:
        return None
    alive = [pid for pid in round_participants
             if pid in players and players[pid].get("alive")]
    if len(alive) == 1:
        return _trigger_round_end_locked(alive[0])
    return None


# ---------------------------------------------------------------------------
# Tiny WebSocket implementation (RFC 6455 subset)
# Browsers need: handshake, masked frames from client, plain frames from us,
# plus ping -> pong and close. That is all we implement - on purpose.
# ---------------------------------------------------------------------------
def ws_accept(key):
    """Sec-WebSocket-Accept value for a client key: base64(SHA1(key+GUID)).
    Straight from RFC 6455; shared by both transports (raw socket + HTTP)."""
    digest = hashlib.sha1((key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


class WebSocketClient:
    def __init__(self, conn, addr, rfile=None):
        # rfile: in CLOUD mode the HTTP handler already parsed the request
        # headers from its buffered reader, so frame bytes must be read
        # from that same buffered reader (never mix rfile with raw recv
        # on the same socket or bytes could be lost). In LOCAL mode rfile
        # is None and we read straight from the socket, exactly as before.
        # Browsers send no frames before the 101 reply, so nothing is
        # sitting in the buffer yet when the upgrade happens.
        self.conn = conn
        self.addr = addr
        self.rfile = rfile
        self.send_lock = threading.Lock()  # never mix up two frames mid-send
        self.player_id = None              # filled in after the "join" message
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def _send_101(self, key):
        reply = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {ws_accept(key)}\r\n"
            "\r\n"
        )
        self.conn.sendall(reply.encode("ascii"))
        return True

    # -- handshake ----------------------------------------------------------
    def handshake(self):
        """LOCAL mode: read the browser's Upgrade request off the raw
        socket and reply 101 Switching Protocols."""
        request = b""
        while b"\r\n\r\n" not in request:
            chunk = self.conn.recv(4096)
            if not chunk:
                return False
            request += chunk
        # Find the Sec-WebSocket-Key header (case-insensitive).
        key = None
        for line in request.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        if not key:
            return False
        return self._send_101(key)

    def handshake_with_key(self, key):
        """CLOUD mode: the HTTP handler already parsed the headers and
        handed us the Sec-WebSocket-Key - just send the 101 reply."""
        return self._send_101(key)

    # -- frame decoding (client -> server, always masked) -------------------
    def read_exact(self, n):
        """Read exactly n bytes, or raise ConnectionError if the client left."""
        buf = b""
        while len(buf) < n:
            if self.rfile is not None:
                chunk = self.rfile.read(n - len(buf))
            else:
                chunk = self.conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("client closed the connection")
            buf += chunk
        return buf

    def read_frame(self):
        """Read one frame. Returns (opcode, payload bytes)."""
        b1, b2 = self.read_exact(2)
        opcode = b1 & 0x0F
        masked = b2 & 0x80
        length = b2 & 0x7F
        if length == 126:                       # 16-bit extended length
            length = struct.unpack(">H", self.read_exact(2))[0]
        elif length == 127:                     # 64-bit extended length
            length = struct.unpack(">Q", self.read_exact(8))[0]
        mask_key = self.read_exact(4) if masked else None
        payload = bytearray(self.read_exact(length)) if length else bytearray()
        if mask_key:                            # unmask: XOR each byte
            for i in range(length):
                payload[i] ^= mask_key[i % 4]
        return opcode, bytes(payload)

    # -- frame encoding (server -> client, never masked) --------------------
    def send_text(self, text):
        """Send one text frame (opcode 1). Safe to call from any thread."""
        payload = text.encode("utf-8")
        header = bytes([0x81])                  # FIN bit set + opcode 1 (text)
        if len(payload) < 126:
            header += bytes([len(payload)])
        elif len(payload) < 65536:
            header += bytes([126]) + struct.pack(">H", len(payload))
        else:
            header += bytes([127]) + struct.pack(">Q", len(payload))
        with self.send_lock:
            self.conn.sendall(header + payload)

    def send_frame(self, opcode, payload=b""):
        """Send a bare control frame (pong = 10, close = 8)."""
        header = bytes([0x80 | opcode, len(payload)])
        with self.send_lock:
            self.conn.sendall(header + payload)

    def send_json(self, obj):
        try:
            self.send_text(json.dumps(obj))
        except OSError:
            pass  # client already gone; its read loop will clean up

    def close(self):
        try:
            self.send_frame(8)
        except OSError:
            pass
        try:
            self.conn.close()
        except OSError:
            pass


def broadcast(obj, exclude_id=None):
    """Send a JSON message to every connected player (optionally skip one)."""
    text = json.dumps(obj)
    with lock:
        targets = [c for pid, c in clients.items() if pid != exclude_id]
    for client in targets:
        try:
            client.send_text(text)
        except OSError:
            pass


def syschat(client, text, admin_says_name="SERVER"):
    """Send a system chat event: to one client if `client` is given,
    otherwise broadcast to everyone. CALLER MUST NOT hold `lock`."""
    msg = {"type": "event", "event": "chat", "id": 0,
           "name": admin_says_name, "admin": False, "text": text}
    if client is None:
        broadcast(msg)
    else:
        client.send_json(msg)


# ---------------------------------------------------------------------------
# Game logic: handle each JSON message from a client
# ---------------------------------------------------------------------------
def is_number_list(v, n):
    return isinstance(v, list) and len(v) == n and all(
        isinstance(x, (int, float)) for x in v)


def dist3d(a, b):
    """Straight-line distance between two [x,y,z] positions."""
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def body_centre(p):
    """Body centre = feet + 1.0m up (0.75m crouched); explosions + LOS."""
    centre = 0.75 if p.get("crouch") else 1.0
    return [p["pos"][0], p["pos"][1] + centre, p["pos"][2]]


# Projectile ids that have already exploded (so a duplicated explosion
# message - or a cheating client - cannot farm infinite AoE damage).
exploded_proj_ids = set()


def rate_limited(player, weapon):
    """True if this player hit with `weapon` too recently (basic check).
    Caller holds `lock`. Accepted hits update the timestamp."""
    now = time.monotonic()
    last = player["_last_hit_at"].get(weapon, 0.0)
    if now - last < MIN_HIT_INTERVAL.get(weapon, 0.1):
        return True
    player["_last_hit_at"][weapon] = now
    return False


def apply_damage_locked(attacker_id, victim_id, damage, weapon,
                        extra_events=None, check_round_end=True):
    """Apply `damage` to a victim. CALLER MUST HOLD `lock`.
    Returns a hit/death event dict, or None if nothing happened; any
    roundEnd event is appended to `extra_events` when given.
    This is the kill-credit point: deaths/streaks, +25 XP per kill,
    sticks scoring by weapon/kind, gungame advance/demote, persistence
    saves and the elimination/roundEnd check all hook in here.
    Suicide counts a death but never a kill, ladder advance or points
    (in gungame only a melee kill demotes the victim one gun).
    `check_round_end=False` is
    used by the explosion path so a whole blast settles before the
    last-alive check runs (double kills -> no winner)."""
    if damage <= 0:
        return None
    victim = players.get(victim_id)
    attacker = players.get(attacker_id)
    if not victim or not victim.get("alive"):
        return None
    victim["hp"] = max(0, int(victim.get("hp", 100)) - int(round(damage)))
    died = victim["hp"] <= 0
    gungame_winner_id = None
    if died:
        victim["alive"] = False
        victim["deaths"] = victim.get("deaths", 0) + 1
        victim["streak"] = 0
        is_suicide = attacker is None or attacker_id == victim_id
        if not is_suicide and attacker is not None:
            attacker["kills"] = attacker.get("kills", 0) + 1
            attacker["roundKills"] = attacker.get("roundKills", 0) + 1
            attacker["xp"] = attacker.get("xp", 0) + 25
            attacker["level"] = level_from_xp(attacker["xp"])
            if room_mode == "sticks":
                if weapon == "ballistic":
                    attacker["score"] = attacker.get("score", 0) + 2
                elif weapon == "tomahawk":
                    attacker["score"] = attacker.get("score", 0) + 1
                    victim["score"] = 0
                else:   # crossbow, melee and anything else credited
                    attacker["score"] = attacker.get("score", 0) + 1
                # A sticks kill refunds +1 ballistic & +1 crossbow ammo.
                pool = attacker.setdefault("sticksAmmo", dict(STICKS_AMMO_MAX))
                pool["ballistic"] = pool.get("ballistic", 3) + 1
                pool["crossbow"] = pool.get("crossbow", 4) + 1
            elif room_mode == "gungame":
                idx = _gun_index(attacker)
                if weapon == "ballistic" and idx >= len(GUNGAME_LADDER) - 1:
                    gungame_winner_id = attacker_id
                else:
                    idx = min(len(GUNGAME_LADDER) - 1, idx + 1)
                    attacker["gunIndex"] = idx
                    attacker["weapon"] = GUNGAME_LADDER[idx]
                # Grenades reset with each kill (back to the max of 3).
                attacker["grenades"] = MAX_GRENADES
        # Dying does NOT drop you a gun in gungame — except being killed
        # by melee, which demotes the victim exactly one gun.
        if room_mode == "gungame" and weapon == "melee" and not is_suicide:
            victim["gunIndex"] = max(0, _gun_index(victim) - 1)
            victim["weapon"] = GUNGAME_LADDER[victim["gunIndex"]]
        persist_player(victim)
        if not is_suicide and attacker is not None:
            persist_player(attacker)
        if check_round_end:
            ev = _maybe_round_end_locked(gungame_winner_id)
            if ev is not None and extra_events is not None:
                extra_events.append(ev)
    event = {
        "type": "event", "event": "death" if died else "hit",
        "victim": victim_id, "killer": attacker_id,
        "victimName": victim.get("name", "?"),
        "killerName": attacker.get("name", "?") if attacker else "?",
        "hp": victim["hp"], "weapon": weapon, "damage": int(round(damage)),
    }
    if attacker is not None:
        event["killerGunIndex"] = attacker.get("gunIndex", 0)
        event["killerScore"] = attacker.get("score", 0)
    return event


def handle_message(client, msg):
    """One player message in, game rules applied, events broadcast out."""
    global next_id, room_mode, room_map
    mtype = msg.get("type")

    if mtype == "join":
        name = str(msg.get("name") or "Player")[:20].strip() or "Player"
        # --- join gates (BEFORE creating any player; order PIN, then
        # whitelist). The admin name bypasses both gates entirely.
        _is_admin_name = normalize_name(name) == "chrisadmin"
        _denied_reason = None
        if not _is_admin_name:
            _set = settings_snapshot()
            if _set["pinEnabled"] and str(msg.get("pin") or "") != _set["pinCode"]:
                _denied_reason = "🔒 Wrong PIN — ask the host for the room PIN"
            elif _set["whitelistEnabled"] and normalize_name(name) not in _set["whitelist"]:
                _denied_reason = "🔒 Whitelist only"
        if _denied_reason is None:
            # One user per username: typed name or display name already in use.
            _want_key = normalize_name(name)
            _want_display = normalize_name("Chris" if _is_admin_name else name)
            with lock:
                for _p in players.values():
                    if _p.get("_profileKey") == _want_key or normalize_name(_p.get("name", "")) == _want_display:
                        _denied_reason = "⛔ That username is already in use — pick another name"
                        break
        if _denied_reason is not None:
            client.send_json({"type": "denied", "reason": _denied_reason})
            try:
                client.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client.close()
            return
        with lock:
            # The first player's valid mode/map choices set the room.
            if not players:
                if msg.get("mode") in MODES:
                    room_mode = msg["mode"]
                if msg.get("map") in MAP_NAMES:
                    room_map = msg["map"]
            profile = load_profile_for_name(name)
            is_admin_name = normalize_name(name) == "chrisadmin"
            display_name = "Chris" if is_admin_name else name   # admin shows as Chris
            pid = next_id
            next_id += 1
            spawn = next_spawn()
            players[pid] = {
                "name": display_name, "pos": list(spawn), "yaw": 0.0, "pitch": 0.0,
                "hp": 100, "alive": True,
                "kills": profile["kills"], "deaths": profile["deaths"],
                "wins": profile["wins"], "streak": profile["streak"],
                "bestStreak": profile["bestStreak"],
                "xp": profile["xp"], "level": profile["level"],
                "score": 0, "roundKills": 0, "gunIndex": 0, "crouch": False, "sliding": False,
                "admin": False, "_adminName": is_admin_name, "_profileKey": normalize_name(name),
                "nuke": dict(profile.get("nuke") or {}),
                "weapon": "pistol", "grenades": MAX_GRENADES,
                "_last_hit_at": {},   # weapon -> time of last accepted hit
                "_last_melee_at": 0.0, "_last_chat_at": 0.0,
            }
            reset_sticks_ammo(players[pid])
            players[pid]["weapon"] = default_weapon_for_player(players[pid])
            clients[pid] = client
            round_participants.add(pid)   # mid-round joiners join the round
            if room_mode == "sticks" and _sticks_timer is None and round_state == "playing":
                _schedule_sticks_locked()
            online = len(players)
            welcome = {
                "type": "welcome", "id": pid, "spawn": spawn,
                "mode": room_mode, "map": room_map,
                "myProfile": profile_snapshot_from_player(players[pid]),
            }
        client.player_id = pid
        print(f"[join] #{pid} {name!r} from {client.addr[0]} "
              f"({online} player(s) online)", flush=True)
        # Tell the new player their id + spawn point so their game can start.
        client.send_json(welcome)
        syschat(None, f"{display_name} joined the game")
        return

    # Everything below needs a joined player.
    pid = client.player_id
    if pid is None:
        return

    if mtype == "chat":
        # Player chat ("/..." texts are COMMANDS only, never broadcast as
        # chat). Rate limited to ~1 message per 0.5s per player; a limited
        # message is dropped silently and does not move the stamp.
        text = str(msg.get("text") or "").strip()[:200]
        if not text:
            return

        def _sysmsg(t):
            return {"type": "event", "event": "chat", "id": 0,
                    "name": "SERVER", "admin": False, "text": t}

        ADMIN_DENIED = ("⛔ Admins only.\n"
                        "👑 To get admin powers:\n"
                        "1) Rejoin with your name exactly: CHRISadmin\n"
                        "2) Open chat (Enter) and type: /admin 5038\n"
                        "3) Done — you're admin for this session.")
        chat_event = None        # broadcast after the lock is released
        reply_text = None        # sender-only syschat after the lock
        reset_payload = None     # (state, roundStart, welcomes) to send after
        kick_target = None       # WebSocketClient to close after the lock
        kick_targets = []        # whitelist-enforcement kicks after the lock
        with lock:
            player = players.get(pid)
            if not player:
                return
            now = time.monotonic()
            if now - player.get("_last_chat_at", 0.0) < 0.5:
                return
            player["_last_chat_at"] = now
            if not text.startswith("/"):
                chat_event = {"type": "event", "event": "chat", "id": pid,
                              "name": player.get("name", "?"),
                              "admin": bool(player.get("admin", False)),
                              "text": text}
            else:
                parts = text[1:].split()
                cmd = parts[0].lower() if parts else ""
                args = parts[1:] if parts else []
                is_admin = bool(player.get("admin", False))
                if cmd == "admin":
                    # Silent on failure: a wrong password (or a non-admin
                    # join name) gets NO reply at all.
                    if player.get("_adminName") and args and args[0] == "5038":
                        player["admin"] = True
                        reply_text = "🔑 Admin unlocked"
                elif cmd == "help":
                    if not is_admin:
                        reply_text = None  # silent for non-admins (like a wrong password)
                    else:
                        reply_text = (
                            "Admin commands:\n"
                            "/admin 5038 — unlock admin (join name must be CHRISadmin)\n"
                            "/resetpoints — zero all scores (gungame: gunIndex too)\n"
                            "/resetround — start a fresh round\n"
                            "/setmode <normal|gungame|sticks>\n"
                            "/setmap <depot|canyon|town>\n"
                            "/healall — heal all alive players to 100\n"
                            "/setstreak <n> [name] — set a streak (default: you)\n"
                            "/resetprogress <name> — wipe a saved profile\n"
                            "/kick <name> — kick a player\n"
                            "/whitelist — list members; on|off|add <name>|remove <name> — join gate\n"
                            "/pin on|off|set <code> — room PIN gate\n"
                            "/help — this list")
                elif cmd == "whitelist" and not args:
                    if not is_admin:
                        reply_text = None  # silent for non-admins (like a wrong password)
                    else:
                        with settings_lock:
                            wl = list(_settings["whitelist"])
                            wl_on = _settings["whitelistEnabled"]
                        reply_text = (f"📋 Whitelist {'ON' if wl_on else 'OFF'} — {len(wl)} player(s): "
                                      + (", ".join(wl) if wl else "nobody yet (admin: /whitelist add <name>)"))
                elif cmd in ("resetpoints", "resetround", "setmode", "setmap",
                             "healall", "setstreak", "resetprogress", "kick",
                             "whitelist", "pin"):
                    if not is_admin:
                        reply_text = None  # silent for non-admins (like a wrong password)
                    elif cmd == "resetpoints":
                        for p in players.values():
                            p["score"] = 0
                            if room_mode == "gungame":
                                p["gunIndex"] = 0
                                p["weapon"] = GUNGAME_LADDER[0]
                        chat_event = _sysmsg("🎮 Points reset by admin")
                    elif cmd == "resetround":
                        reset_payload = _reset_round_locked()
                    elif cmd == "setmode":
                        if args and args[0] in MODES:
                            room_mode = args[0]
                            reset_payload = _reset_round_locked()
                        else:
                            reply_text = "❌ Usage: /setmode <normal|gungame|sticks>"
                    elif cmd == "setmap":
                        if args and args[0] in MAP_NAMES:
                            room_map = args[0]
                            reset_payload = _reset_round_locked()
                        else:
                            reply_text = "❌ Usage: /setmap <depot|canyon|town>"
                    elif cmd == "healall":
                        for p in players.values():
                            if p.get("alive"):
                                p["hp"] = 100
                        reply_text = "💚 Healed all alive players"
                    elif cmd == "setstreak":
                        target = None
                        value = None
                        if args:
                            try:
                                value = max(0, min(999, int(args[0])))
                            except ValueError:
                                value = None
                        if value is None:
                            reply_text = "❌ Usage: /setstreak <n> [name]"
                        elif len(args) > 1:
                            want = normalize_name(" ".join(args[1:]))
                            for p in players.values():
                                if normalize_name(p.get("name", "")) == want:
                                    target = p
                                    break
                            if target is None:
                                reply_text = f"❌ Player not found: {' '.join(args[1:])}"
                        else:
                            target = player
                        if target is not None:
                            target["streak"] = value
                            target["bestStreak"] = max(target.get("bestStreak", 0), value)
                            persist_player(target)
                            reply_text = f"⭐ Streak set to {value} for {target.get('name', '?')}"
                    elif cmd == "resetprogress":
                        if not args:
                            reply_text = "❌ Usage: /resetprogress <name>"
                        else:
                            raw_name = " ".join(args)
                            key = normalize_name(raw_name)
                            with progress_lock:
                                existing = _profiles.get(key) or {}
                                display = existing.get("name") or raw_name
                                _profiles[key] = _sanitize_profile(display, {})
                                _write_profiles_locked()
                            for p in players.values():
                                if normalize_name(p.get("name", "")) == key:
                                    p["wins"] = 0
                                    p["kills"] = 0
                                    p["deaths"] = 0
                                    p["streak"] = 0
                                    p["bestStreak"] = 0
                                    p["xp"] = 0
                                    p["level"] = level_from_xp(0)
                                    p["nuke"] = {m: False for m in ("normal", "gungame", "sticks")}
                                    persist_player(p)
                                    break
                            reply_text = f"🧹 Progress reset for {raw_name}"
                    elif cmd == "kick":
                        if not args:
                            reply_text = "❌ Usage: /kick <name>"
                        else:
                            want = normalize_name(" ".join(args))
                            found = None
                            for tpid, p in players.items():
                                if normalize_name(p.get("name", "")) == want:
                                    found = (tpid, p)
                                    break
                            if found is None:
                                reply_text = f"❌ Player not found: {' '.join(args)}"
                            else:
                                kick_target = clients.get(found[0])
                                chat_event = _sysmsg(
                                    f"🥾 {found[1].get('name', '?')} was kicked by admin")
                    elif cmd == "whitelist":
                        sub = args[0].lower() if args else ""
                        if sub == "on":
                            with settings_lock:
                                _settings["whitelistEnabled"] = True
                                _save_settings_locked()
                                _wl = set(_settings["whitelist"])
                            # Live enforcement: kick everyone not whitelisted.
                            for _pid, _p in players.items():
                                if _p.get("_adminName"):
                                    continue
                                if (_p.get("_profileKey") or normalize_name(_p.get("name", ""))) not in _wl:
                                    _c = clients.get(_pid)
                                    if _c is not None:
                                        kick_targets.append(_c)
                            chat_event = _sysmsg(
                                "🔒 Whitelist ON (only listed players can join)")
                        elif sub == "off":
                            with settings_lock:
                                _settings["whitelistEnabled"] = False
                                _save_settings_locked()
                            chat_event = _sysmsg("🔓 Whitelist OFF")
                        elif sub in ("add", "remove") and len(args) > 1:
                            typed = " ".join(args[1:])
                            key = normalize_name(typed)
                            with settings_lock:
                                present = key in _settings["whitelist"]
                                wl_enabled_now = _settings["whitelistEnabled"]
                                if sub == "add" and not present:
                                    _settings["whitelist"].append(key)
                                    _save_settings_locked()
                                elif sub == "remove" and present:
                                    _settings["whitelist"].remove(key)
                                    _save_settings_locked()
                            if sub == "remove" and present and wl_enabled_now:
                                # Removed while online + gate on: kick them now.
                                for _pid, _p in players.items():
                                    if _p.get("_profileKey") == key and not _p.get("_adminName"):
                                        _c = clients.get(_pid)
                                        if _c is not None:
                                            kick_targets.append(_c)
                                        break
                            if sub == "add":
                                reply_text = f"✅ {typed} added"
                            elif present:
                                reply_text = f"✅ {typed} removed"
                            else:
                                reply_text = f"❌ {typed} is not on the whitelist"
                        else:
                            reply_text = "❌ Usage: /whitelist on|off|add <name>|remove <name>"
                    elif cmd == "pin":
                        sub = args[0].lower() if args else ""
                        if sub == "on":
                            with settings_lock:
                                _settings["pinEnabled"] = True
                                _save_settings_locked()
                            chat_event = _sysmsg("🔒 Room PIN ON")
                        elif sub == "off":
                            with settings_lock:
                                _settings["pinEnabled"] = False
                                _save_settings_locked()
                            chat_event = _sysmsg("🔓 Room PIN OFF")
                        elif sub == "set":
                            code = args[1].strip() if len(args) > 1 else ""
                            if 1 <= len(code) <= 32:
                                with settings_lock:
                                    _settings["pinCode"] = code
                                    _save_settings_locked()
                                reply_text = "✅ Room PIN updated"
                            else:
                                reply_text = "❌ Usage: /pin set <code> (1-32 chars)"
                        else:
                            reply_text = "❌ Usage: /pin on|off|set <code>"
                elif cmd == "":
                    reply_text = ("Type /help for commands." if is_admin else None)
                else:
                    reply_text = ("Unknown command. /help (admin)" if is_admin else None)
        # All sends happen OUTSIDE the lock (broadcast takes it itself).
        for _kt in kick_targets:
            try:
                _kt.send_json({"type": "denied", "reason": "🔒 Whitelist only — you were removed"})
            except Exception:
                pass
            try:
                _kt.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            _kt.close()
        if kick_target is not None:
            try:
                kick_target.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            kick_target.close()
        if reset_payload is not None:
            _send_round_reset(*reset_payload)
        if chat_event is not None:
            broadcast(chat_event)
        if reply_text is not None:
            syschat(client, reply_text)

    elif mtype == "nuke":
        # Secret weapon: consume this mode's earned nuke to instantly
        # win the round. Round resets never clear it - only use does.
        nuke_event = None
        nuke_denied = False
        with lock:
            player = players.get(pid)
            if not player or not player.get("alive"):
                return
            nukes = player.get("nuke") if isinstance(player.get("nuke"), dict) else {}
            if not nukes.get(room_mode) or round_state != "playing":
                nuke_denied = True
            else:
                if not isinstance(player.get("nuke"), dict):
                    player["nuke"] = {m: False for m in ("normal", "gungame", "sticks")}
                player["nuke"][room_mode] = False
                persist_player(player)
                nuke_event = _trigger_round_end_locked(pid, nuke=True)
        if nuke_denied:
            syschat(client, "☢️ No nuke ready — reach a 10-win streak in this mode.")
        elif nuke_event is not None:
            broadcast(nuke_event)

    if mtype == "state":
        # The client reports where it is; we just store and relay it later
        # in the 20 Hz snapshot. (Position is trusted - this is a friendly
        # LAN game between friends, not a public ranked server!)
        pos, yaw, pitch = msg.get("pos"), msg.get("yaw", 0.0), msg.get("pitch", 0.0)
        if is_number_list(pos, 3) and isinstance(yaw, (int, float)) \
                and isinstance(pitch, (int, float)):
            with lock:
                if pid in players:
                    players[pid]["pos"] = [float(pos[0]), float(pos[1]), float(pos[2])]
                    players[pid]["yaw"] = float(yaw)
                    players[pid]["pitch"] = float(pitch)
                    if "crouch" in msg:
                        players[pid]["crouch"] = bool(msg.get("crouch"))
                    if "sliding" in msg:
                        players[pid]["sliding"] = bool(msg.get("sliding"))

    elif mtype == "weapon":
        # Client switched weapon (keys / wheel). Accept any weapon from
        # the union of all loadouts so new guns switch cleanly, and store
        # it so snapshots tell other clients which model to draw. Mode
        # validation is enforced authoritatively at hit/projectile time.
        weapon = msg.get("weapon")
        if weapon in SWITCHABLE_WEAPONS:
            with lock:
                if pid in players:
                    players[pid]["weapon"] = weapon

    elif mtype == "shoot":
        # Relay the shot to everyone ELSE so they can draw the tracer.
        # (Grenade-launcher shots are skipped by clients - they get a
        # simulated projectile via the "projectile" message instead.)
        with lock:
            shooter_alive = pid in players and players[pid]["alive"]
        if not shooter_alive:
            return
        broadcast({
            "type": "event", "event": "shoot", "id": pid,
            "weapon": msg.get("weapon", "pistol"),
            "fromPos": msg.get("fromPos"), "dir": msg.get("dir"),
        }, exclude_id=pid)

    elif mtype == "hit":
        # Hitscan result from the client's raycast. The client only says
        # WHO was hit, with WHICH weapon, at WHAT distance - the server
        # looks up the damage and applies it (client damage is ignored).
        #   pistol/sniper: {targetId, weapon, distance, headshot?}
        #   shotgun:       {targetId, weapon:"shotgun", pellets:[d,...],
        #                   pelletHeads?:[bool,...] parallel to pellets}
        # Headshots deal x2 (single flag, or per-pellet flag).
        target_id = msg.get("targetId")
        weapon = msg.get("weapon", "pistol")
        if weapon not in HITSCAN_WEAPONS:
            return
        extra_events = []
        with lock:
            shooter = players.get(pid)
            victim = players.get(target_id)
            if not shooter or not victim:
                return
            if not shooter.get("alive") or not victim.get("alive") or pid == target_id:
                return  # dead players can't shoot, dead players can't be hit
            # --- mode validation (before LOS/rate-limit, slot not consumed)
            if not weapon_allowed(shooter, weapon):
                return
            # --- server validation: line-of-sight wall check ---------------
            # Segment from the shooter's stored eye to the victim's stored
            # centre must not pass through any occluder (wall/building/floor).
            # A shot through a building is silently rejected (no damage, and
            # it does not consume the shooter's rate-limit slot).
            if segment_blocked(eye_pos(shooter), body_centre(victim), active_map()["occluders"]):
                return
            # --- max-range validation (client-claimed distance) ------------
            claimed = msg.get("distance")
            if not isinstance(claimed, (int, float)):
                claimed = dist3d(eye_pos(shooter), body_centre(victim))
            if weapon in MAX_HIT_RANGE and float(claimed) > MAX_HIT_RANGE[weapon]:
                return  # beyond the weapon's max range: impossible shot
            was_headshot = False
            if weapon == "shotgun":
                pellets = msg.get("pellets")
                if not isinstance(pellets, list) or not pellets:
                    pellets = [claimed]
                heads = msg.get("pelletHeads")
                if not isinstance(heads, list):
                    heads = []
                # Pellets claimed beyond 60m are dropped one by one;
                # a pellet flagged in pelletHeads deals 1.5x.
                damage = 0
                for i, d in enumerate(pellets[:8]):
                    if not isinstance(d, (int, float)) or float(d) > SHOTGUN_MAX_RANGE:
                        continue
                    pdmg = shotgun_pellet_damage(float(d))
                    if i < len(heads) and heads[i]:
                        pdmg *= 1.5
                        was_headshot = True
                    damage += pdmg
                if damage <= 0:
                    return
            else:
                damage = WEAPON_DAMAGE[weapon]
                if msg.get("headshot"):
                    damage *= 1.5
                    was_headshot = True
            if rate_limited(shooter, weapon):
                return
            event = apply_damage_locked(pid, target_id, damage, weapon, extra_events)
            if event is not None and was_headshot:
                event["headshot"] = True
        if event:
            broadcast(event)  # everyone hears about hits and deaths right away
            for extra in extra_events:
                broadcast(extra)

    elif mtype == "melee":
        # E key. The client checks range/facing/walls locally; the server
        # re-checks alive + stored-position distance <= 2.8m, line-of-sight
        # (eye->centre not through a wall) + 500ms cooldown (2 hits/sec). Damage 50 —
        # except in gungame, where melee is a one-tap kill.
        target_id = msg.get("targetId")
        extra_events = []
        with lock:
            attacker = players.get(pid)
            victim = players.get(target_id)
            if not attacker or not victim:
                return
            if not attacker.get("alive") or not victim.get("alive") or pid == target_id:
                return
            if dist3d(attacker["pos"], victim["pos"]) > MELEE_RANGE:
                return
            if segment_blocked(eye_pos(attacker), body_centre(victim),
                               active_map()["occluders"]):
                return  # wall between you and the victim: no melee through it
            now = time.monotonic()
            if now - attacker.get("_last_melee_at", 0.0) < MIN_HIT_INTERVAL["melee"]:
                return
            attacker["_last_melee_at"] = now
            melee_dmg = 999 if room_mode == "gungame" else WEAPON_DAMAGE["melee"]
            event = apply_damage_locked(pid, target_id,
                                        melee_dmg, "melee", extra_events)
        if event:
            broadcast(event)
            for extra in extra_events:
                broadcast(extra)

    elif mtype == "projectile":
        # A grenade-launcher shell OR a thrown grenade leaving the shooter's
        # gun/hand. The shooter simulates it locally; we relay the spawn
        # (pos/vel/owner/id) so every other client simulates it identically.
        # Thrown grenades cost 1 from the server-side count (max 3; refilled
        # on respawn, and on each kill in gungame): a 4th throw is silently
        # rejected, never relayed. Allowed in every mode incl. gungame.
        # Sticks in sticks mode draw from per-life ammo pools instead
        # (ballistic 3 @<0.5s rejected, crossbow 4 @<1.0s rejected,
        # tomahawk 1): an accepted spawn decrements + stamps the pool;
        # a rejected one changes nothing and is never relayed.
        kind = msg.get("kind")
        proj_id = msg.get("id")
        if kind not in EXPLOSION_RADII or proj_id is None:
            return
        if not is_number_list(msg.get("pos"), 3) \
                or not is_number_list(msg.get("vel"), 3):
            return
        with lock:
            thrower = players.get(pid)
            if not thrower or not thrower.get("alive"):
                return
            if kind == "thrown":
                if thrower.get("grenades", 0) <= 0:
                    return  # out of grenades - server says no
                thrower["grenades"] -= 1
            elif room_mode == "sticks" and kind in STICKS_AMMO_MAX:
                pool = thrower.get("sticksAmmo") or {}
                if pool.get(kind, STICKS_AMMO_MAX[kind]) <= 0:
                    return  # pool empty for this life - server says no
                now = time.monotonic()
                last = (thrower.get("_sticks_last_shot") or {}).get(kind, 0.0)
                if now - last < STICKS_MIN_INTERVAL.get(kind, 0.0):
                    return  # fired too recently - no decrement, no stamp
                thrower.setdefault("sticksAmmo", dict(STICKS_AMMO_MAX))
                thrower["sticksAmmo"][kind] = \
                    thrower["sticksAmmo"].get(kind, STICKS_AMMO_MAX[kind]) - 1
                thrower.setdefault("_sticks_last_shot", {})[kind] = now
            elif not weapon_allowed(thrower, kind):
                return  # mode/ladder validation for launcher/ballistic/...
        broadcast({
            "type": "projectile", "kind": kind, "id": proj_id,
            "pos": msg["pos"], "vel": msg["vel"], "owner": pid,
        }, exclude_id=pid)

    elif mtype == "explode":
        # A projectile detonated (launcher on impact, thrown after its 2s
        # fuse). The server validates it once per projId, then applies AoE
        # damage to EVERY player in radius using stored positions -
        # including the owner (self-damage is real). Launcher max 100
        # (r=7.0), thrown max 70 (r=6.0), falling linearly to 10 at the
        # edge - but a victim with a wall between the blast and their
        # body centre takes NO damage (line-of-sight checked per victim).
        # Direct kinds (ballistic/crossbow/tomahawk) instead deal their
        # FULL 100 to any victim within 0.8m - no falloff, no min-10.
        pos = msg.get("pos")
        kind = msg.get("kind", "launcher")
        proj_id = msg.get("id", msg.get("projId"))
        if not is_number_list(pos, 3) or kind not in EXPLOSION_RADII:
            return
        extra_events = []
        with lock:
            owner = players.get(pid)
            if owner is None:
                return
            # Mode/ladder validation (thrown grenades are allowed in every
            # mode incl. gungame). Checked before the projId is recorded so
            # a rejected blast does not burn its id.
            if kind != "thrown" and not weapon_allowed(owner, kind):
                return
            if proj_id is not None:
                if proj_id in exploded_proj_ids:
                    return  # duplicate explosion report - ignore
                exploded_proj_ids.add(proj_id)
                if len(exploded_proj_ids) > 1000:   # keep the set bounded
                    exploded_proj_ids.clear()
                    exploded_proj_ids.add(proj_id)
            max_damage = EXPLOSION_MAX_DAMAGE[kind]
            radius = EXPLOSION_RADII[kind]
            blast = [float(pos[0]), float(pos[1]), float(pos[2])]
            occluders = active_map()["occluders"]
            final_ballistic = (room_mode == "gungame" and kind == "ballistic"
                                and _gun_index(owner) >= len(GUNGAME_LADDER) - 1)
            events = []
            for vid, victim in list(players.items()):
                if not victim.get("alive"):
                    continue
                d = dist3d(blast, body_centre(victim))
                if kind in DIRECT_KINDS:
                    dmg = max_damage if d <= radius else 0
                else:
                    dmg = explosion_damage(d, max_damage, radius)
                # (Owner exempt: their own blast is at their position, and
                # the segment there is ~zero-length / on a floor boundary.)
                if dmg > 0 and vid != pid and segment_blocked(blast, body_centre(victim), occluders):
                    continue  # wall/floor between blast and victim: sheltered
                if dmg > 0:
                    ev = apply_damage_locked(pid, vid, dmg, kind, extra_events,
                                             check_round_end=False)
                    if ev:
                        events.append(ev)
            # Deferred roundEnd check: the whole blast has settled now.
            gungame_winner = pid if (final_ballistic and any(
                ev.get("event") == "death" and ev.get("killer") == pid
                for ev in events)) else None
            ev_round = _maybe_round_end_locked(gungame_winner)
            if ev_round is not None:
                extra_events.append(ev_round)
        # Effects for everyone except the owner (they already did it locally;
        # dedupe by projId on their side if this ever changes).
        broadcast({
            "type": "event", "event": "explode",
            "pos": pos, "owner": pid, "kind": kind, "projId": proj_id,
        }, exclude_id=pid)
        for ev in events:
            broadcast(ev)
        for extra in extra_events:
            broadcast(extra)

    elif mtype == "respawn":
        # Normal: death eliminates you until the round resets, so respawn
        # requests are ignored entirely (no welcome). Gungame and sticks
        # accept it immediately (sticks = instant respawn, no spectate);
        # gungame gunIndex is preserved (demotion already happened at
        # death). HP/position/grenades/sticks pools reset per life.
        if room_mode == "normal":
            return
        with lock:
            player = players.get(pid)
            if not player or player.get("alive"):
                return  # only dead players may respawn
            spawn = next_spawn()
            player["hp"] = 100
            player["alive"] = True
            player["pos"] = list(spawn)
            player["crouch"] = False
            player["sliding"] = False
            player["grenades"] = MAX_GRENADES   # 3 fresh grenades each life
            reset_sticks_ammo(player)           # full pools for the new life
            player["weapon"] = default_weapon_for_player(player)
            welcome = {
                "type": "welcome", "id": pid, "spawn": spawn,
                "mode": room_mode, "map": room_map,
                "myProfile": profile_snapshot_from_player(player),
            }
        client.send_json(welcome)
        broadcast({"type": "event", "event": "respawn", "id": pid})

    elif mtype == "setMode":
        mode_val = msg.get("mode")
        if mode_val not in MODES:
            return
        with lock:
            room_mode = mode_val
            state_msg, round_event, welcomes = _reset_round_locked()
        _send_round_reset(state_msg, round_event, welcomes)

    elif mtype == "setMap":
        map_val = msg.get("map")
        if map_val not in MAP_NAMES:
            return
        with lock:
            room_map = map_val
            state_msg, round_event, welcomes = _reset_round_locked()
        _send_round_reset(state_msg, round_event, welcomes)

    elif mtype == "heal":
        # Use the nearest available medkit of the active map within
        # 2.2m horizontally (and |dy| < 3) of the sender's stored pos.
        with lock:
            player = players.get(pid)
            if not player or not player.get("alive"):
                return
            hp_now = int(player.get("hp", 100))
            if hp_now >= 100:
                return
            now = time.monotonic()
            px, py, pz = player["pos"]
            best_idx, best_dist = None, None
            for idx, point in enumerate(active_map()["heals"]):
                if idx < len(heal_until) and heal_until[idx] > now:
                    continue  # this medkit is still on cooldown
                horiz = ((px - point[0]) ** 2 + (pz - point[2]) ** 2) ** 0.5
                if horiz <= 2.2 and abs(py - point[1]) < 3:
                    if best_dist is None or horiz < best_dist:
                        best_idx, best_dist = idx, horiz
            if best_idx is None:
                return
            amount = min(50, 100 - hp_now)
            if amount <= 0:
                return
            player["hp"] = hp_now + amount
            while len(heal_until) <= best_idx:
                heal_until.append(0.0)
            heal_until[best_idx] = now + 20.0
            player["xp"] = player.get("xp", 0) + 5
            player["level"] = level_from_xp(player["xp"])
            persist_player(player)
            event = {"type": "event", "event": "heal", "id": pid,
                     "hp": player["hp"], "amount": amount}
            state_msg = _state_msg_locked()
        broadcast(event)
        broadcast(state_msg)


def _ws_read_loop(client):
    """The ONE WebSocket read loop shared by both transports. It only
    talks to the WebSocketClient object, so local/cloud code paths and
    all game logic (handle_message/broadcast) are identical."""
    while True:
        opcode, payload = client.read_frame()
        if opcode == 8:                     # close frame
            break
        if opcode == 9:                     # ping -> pong (keep-alive)
            client.send_frame(10, payload)
            continue
        if opcode in (1, 2):                # text (or binary) message
            try:
                msg = json.loads(payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue                    # ignore garbled messages
            if isinstance(msg, dict):
                handle_message(client, msg)
        # opcode 0 (continuation) and 10 (pong) need no action here:
        # our clients never send fragmented messages.


def _cleanup_client(client):
    """Disconnect cleanup: forget this player, save their progress,
    drop them from the round, and (normal only) credit a lone
    remaining survivor with the round win where the contract says so."""
    pid = client.player_id
    gone_snapshot = None
    gone_name = None
    extra_events = []
    state_msg = None
    online = 0
    if pid is not None:
        with lock:
            gone = players.pop(pid, None)
            clients.pop(pid, None)
            online = len(players)
            if gone is not None:
                gone_snapshot = dict(gone)
                gone_name = gone.get("name")
                round_participants.discard(pid)
                ev = _maybe_disconnect_win_locked()
                if ev is not None:
                    extra_events.append(ev)
                    state_msg = _state_msg_locked()
        if gone_snapshot is not None:
            persist_player(gone_snapshot)
            print(f"[leave] #{pid} {gone_name!r} disconnected "
                  f"({online} player(s) online)", flush=True)
            for ev in extra_events:
                broadcast(ev)
            if state_msg is not None:
                broadcast(state_msg)
    client.close()


def handle_client(client):
    """LOCAL mode entry point: handshake off the raw socket, then loop.
    (Runs in its own thread per connection.)"""
    try:
        if not client.handshake():
            return
        _ws_read_loop(client)
    except (ConnectionError, OSError):
        pass                                    # client vanished mid-game
    finally:
        _cleanup_client(client)


def handle_client_handshaken(client):
    """CLOUD mode entry point: the HTTP handler already sent the 101
    reply (handshake_with_key), so go straight into the same loop.
    This runs on the HTTP handler's thread, which is fine: the handler
    thread owns this connection until the socket closes."""
    try:
        _ws_read_loop(client)
    except (ConnectionError, OSError):
        pass
    finally:
        _cleanup_client(client)


def websocket_server():
    """Accept WebSocket connections forever (runs in its own thread)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", WS_PORT))
    srv.listen(50)
    print(f"WebSocket server listening on port {WS_PORT}", flush=True)
    while True:
        conn, addr = srv.accept()
        client = WebSocketClient(conn, addr)
        threading.Thread(target=handle_client, args=(client,), daemon=True).start()


def snapshot_loop():
    """Every 50 ms, broadcast everyone's position/HP to every player."""
    while True:
        time.sleep(SNAPSHOT_INTERVAL)
        with lock:
            if not players:
                continue
            msg = _state_msg_locked()
        broadcast(msg)


# ---------------------------------------------------------------------------
# HTTP server (port 8000) - serves the game files to browsers
# ---------------------------------------------------------------------------
class QuietHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        # directory= makes it serve files from this script's folder,
        # no matter which folder you ran `python3 server.py` from.
        super().__init__(*args, directory=str(HERE), **kwargs)

    def log_message(self, fmt, *args):
        # Keep the terminal tidy: only log joins/leaves, not every file.
        pass

    # -- helpers -------------------------------------------------------------
    def _path_only(self):
        return self.path.split("?", 1)[0]

    def _is_ws_upgrade(self, path):
        """True for a WebSocket upgrade on "/" or "/ws" (cloud mode)."""
        if path not in ("/", "/ws"):
            return False
        return (self.headers.get("Upgrade", "").lower() == "websocket"
                and "upgrade" in self.headers.get("Connection", "").lower())

    def _handle_health(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_status(self):
        """GET /status.json: small JSON snapshot for lobby/status pages.
        Works in both transports (this handler serves local two-port
        and cloud single-port mode alike)."""
        with lock:
            data = {
                "players": [
                    {
                        "name": p.get("name", "?"),
                        "hp": p.get("hp", 100),
                        "alive": bool(p.get("alive")),
                        "kills": p.get("kills", 0),
                        "wins": p.get("wins", 0),
                        "streak": p.get("streak", 0),
                        "level": p.get("level", level_from_xp(p.get("xp", 0))),
                    }
                    for p in players.values()
                ],
                "playerCount": len(players),
                "mode": room_mode,
                "map": room_map,
                "roundState": round_state,
                "aliveCount": sum(1 for p in players.values() if p.get("alive")),
                "roundNum": round_num,
                "whitelistEnabled": settings_snapshot()["whitelistEnabled"],
                "pinEnabled": settings_snapshot()["pinEnabled"],
            }
        body = json.dumps(data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_ws_upgrade(self):
        """CLOUD mode: turn this HTTP connection into a WebSocket game
        connection. Headers were already parsed by BaseHTTPRequestHandler
        (from self.rfile), so the WebSocketClient reads frames from that
        same buffered reader. Then we run the shared game loop on it."""
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400, "missing Sec-WebSocket-Key")
            return
        client = WebSocketClient(self.connection, self.client_address,
                                 rfile=self.rfile)
        try:
            client.handshake_with_key(key)
        except OSError:
            return
        # This connection is a WebSocket now (or closing) - the HTTP
        # handler must NOT try to reuse it for another HTTP request.
        self.close_connection = True
        handle_client_handshaken(client)   # blocks until disconnect

    # -- routing ---------------------------------------------------------------
    def do_GET(self):
        path = self._path_only()
        if path == "/health":               # checked before static files
            self._handle_health()
        elif path == "/status.json":
            self._handle_status()
        elif self._is_ws_upgrade(path):     # "/" or "/ws" upgrade (cloud)
            self._handle_ws_upgrade()
        else:
            super().do_GET()

    def do_POST(self):
        # Browsers always use GET for WebSocket upgrades, but accept the
        # same upgrade on POST too - anything else is not supported.
        if self._is_ws_upgrade(self._path_only()):
            self._handle_ws_upgrade()
        else:
            self.send_error(405, "method not allowed")


def lan_ips():
    """Best-effort list of this machine's LAN IP addresses."""
    ips = []
    # Ask the OS which address it would use to reach the internet (UDP
    # connect sends no traffic - it just picks the outgoing interface).
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    # Plus anything else bound to our hostname, de-duplicated.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = info[4][0]
            if ":" not in ip and ip not in ips:   # IPv4 only
                ips.append(ip)
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith("127.")]


def main():
    if CLOUD_MODE:
        # Single-port cloud mode: HTTP + WebSocket upgrades share $PORT.
        print("=" * 60, flush=True)
        print("LAN FPS CLOUD mode (single port) - starting...", flush=True)
        print(f"  mode: cloud (PORT env set), port: {HTTP_PORT}", flush=True)
        print(f"  bound to 0.0.0.0:{HTTP_PORT} - open your https:// URL to play",
              flush=True)
        print(f"  health check: GET /health on port {HTTP_PORT} -> \"ok\"", flush=True)
        print("=" * 60, flush=True)
        # No separate WebSocket listener here: upgrades arrive on the
        # HTTP socket itself (see QuietHandler._handle_ws_upgrade).
        threading.Thread(target=snapshot_loop, daemon=True).start()
    else:
        ips = lan_ips()
        print("=" * 60, flush=True)
        print("LAN FPS server is running! (local two-port mode)", flush=True)
        print(f"  HOST  (this Chromebook):  http://127.0.0.1:{HTTP_PORT}", flush=True)
        for ip in ips:
            print(f"  GUEST (same Wi-Fi):       http://{ip}:{HTTP_PORT}", flush=True)
        if not ips:
            print("  WARNING: no LAN IP found - are you connected to Wi-Fi?", flush=True)
        print("Leave this terminal open while playing. Ctrl+C stops the server.",
              flush=True)
        print("=" * 60, flush=True)
        threading.Thread(target=websocket_server, daemon=True).start()
        threading.Thread(target=snapshot_loop, daemon=True).start()

    # The HTTP file server runs in the foreground in both modes
    # (in cloud mode it also accepts the WebSocket upgrades).
    httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), QuietHandler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped. Bye!", flush=True)


if __name__ == "__main__":
    main()
