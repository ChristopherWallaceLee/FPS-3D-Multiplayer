#!/usr/bin/env python3
"""
Modes/maps/persistence test suite for server.py (raw-socket, stdlib only).

Covers the shared contract:
  * modes normal|gungame|sticks, maps depot|canyon|town
  * normal elimination (respawn ignored, roundEnd, ~3s auto-reset)
  * GunGame ladder advance/demote + ladder-only weapon validation
  * sticks: instant respawn (no elimination), scoring (ballistic +2,
    crossbow +1, tomahawk +1 & victim score 0), timed most-kills round wins, and
    per-life ammo pools (ballistic 3 / crossbow 4 / tomahawk 1) with
    spawn rate limits enforced by the server
  * depot heal points (+50 capped at 100, rejected when full/far)
  * canyon plateau line-of-sight block + new-gun damage (assault 25)
  * persistence via PROGRESS_FILE (case-insensitive name, wins/streak back)
  * GET /status.json lobby snapshot, headshots (x2, incl. pelletHeads),
    normal-mode unlocks (assault wins>=1, lmg wins>=3, launcher
    streak>=5) and gungame thrown grenades being OFF

This suite starts its OWN server subprocess on alt ports (HTTP 18013 /
WS 18773, never the local 8000/8765 pair) with PROGRESS_FILE pointing at
a temp file that is deleted at the end. It kills only that subprocess.
Every socket wait is timeout-bounded and state is polled (never fixed
long sleeps) so this test can never hang.

Run:  python test_modes.py
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_two_clients import RawWSClient, check, HOST, HERE  # noqa: E402

HTTP_PORT = 18013
WS_PORT = 18773

TOP_KEYS = ("mode", "map", "roundState", "winnerId", "winnerName",
            "aliveCount", "roundNum", "heals", "roundTimeLeft")

# South-open spots clear of every occluder on the 1.5x-scaled maps
# (the x=0 line z=24..36 passes no crate/wall/rock AABB on depot or
# canyon; eye->body-centre stays clear). Pre-scale coords were z20/16/24.
POS_A = [0, 0.5, 30]
POS_B = [0, 0.5, 24]
POS_C = [0, 0.5, 36]


def extract_top(m):
    """Pull top-level round fields out of a message (direct or nested)."""
    top = {}
    if not isinstance(m, dict):
        return top
    for key in TOP_KEYS:
        if key in m:
            top[key] = m[key]
    for nest in ("state", "gameState", "game"):
        sub = m.get(nest)
        if isinstance(sub, dict):
            for key in TOP_KEYS:
                if key in sub:
                    top[key] = sub[key]
    return top


def is_round_end(m):
    return isinstance(m, dict) and (
        m.get("type") == "roundEnd" or m.get("event") == "roundEnd")


def is_heal_event(m, pid=None):
    if not isinstance(m, dict):
        return False
    if m.get("type") != "heal" and m.get("event") != "heal":
        return False
    if pid is None:
        return True
    return pid in (m.get("id"), m.get("victim"), m.get("targetId"),
                   m.get("playerId"))


def snapshot(observer, timeout=5.0):
    """Latest players-bearing message -> (players_by_id, top_fields, raw).

    Accepts any message carrying a `players` list, so it works whether the
    server puts mode/map/... on the snapshot itself or on a companion
    state broadcast (those are merged in from the inbox too).
    """
    msg = observer.wait_for(
        lambda m: isinstance(m.get("players"), list),
        "snapshot with players list", timeout)
    observer.pump(0.3)
    latest, rest = msg, []
    for m in observer.inbox:
        if isinstance(m.get("players"), list):
            latest = m
        else:
            rest.append(m)
    observer.inbox = rest
    top = {}
    for m in rest:
        top.update(extract_top(m))
    top.update(extract_top(latest))
    players = {p["id"]: p for p in latest["players"]}
    return players, top, latest


PUMP_OTHERS = []   # every connected test client; pumped during polls so no
                   # socket buffer fills up and stalls the 20Hz broadcast


def poll_snapshot(observer, predicate, label, timeout=8.0):
    deadline = time.time() + timeout
    last = "no snapshot yet"
    while time.time() < deadline:
        try:
            players, top, raw = snapshot(observer, timeout=2.0)
        except Exception as exc:  # snapshot not arrived yet; keep polling
            last = f"snapshot error: {exc}"
            for c in list(PUMP_OTHERS):
                if c is not observer:
                    try: c.pump(0.1)
                    except Exception: pass
            time.sleep(0.1)
            continue
        last = f"players={players} top={top}"
        try:
            if predicate(players, top):
                return players, top, raw
        except Exception:
            pass  # field/id not present yet - keep polling
        observer.pump(0.15)
        for c in list(PUMP_OTHERS):
            if c is not observer:
                try: c.pump(0.05)
                except Exception: pass
    raise AssertionError(f"{label}: timed out after {timeout}s; last={last}")


def wait_player_field(observer, pid, field, value, label=None, timeout=8.0):
    return poll_snapshot(
        observer,
        lambda pl, top: pid in pl and pl[pid].get(field) == value,
        label or f"player {pid} {field}=={value!r}", timeout)


def wait_hp(observer, pid, hp, timeout=8.0):
    return wait_player_field(observer, pid, "hp", hp,
                             f"player {pid} hp=={hp}", timeout)


def wait_top(observer, key, value, timeout=8.0):
    return poll_snapshot(
        observer, lambda pl, top: top.get(key) == value,
        f"top-level {key}=={value!r}", timeout)


def wait_all_fresh(observer, ids, timeout=8.0):
    """All listed players alive at 100hp (round reset / respawn landed)."""
    def pred(pl, top):
        return all(pid in pl and pl[pid].get("alive") is True
                   and pl[pid].get("hp") == 100 for pid in ids)
    return poll_snapshot(observer, pred,
                         f"players {ids} all alive at 100hp", timeout)


def pump_all(clients, seconds=0.2):
    for c in clients:
        try:
            c.pump(seconds)
        except Exception:
            pass


def drain_events(clients, predicate):
    """Pump briefly, then remove+return every matching inbox message."""
    pump_all(clients, 0.2)
    found = []
    for c in clients:
        for m in list(c.inbox):
            if predicate(m):
                c.inbox.remove(m)
                found.append(m)
    return found


def wait_event(clients, predicate, label, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        pump_all(clients, 0.2)
        for c in clients:
            for m in list(c.inbox):
                if predicate(m):
                    c.inbox.remove(m)
                    return m
    raise AssertionError(f"timed out waiting for event: {label}")


def wait_round_end(clients, observer, winner_id, timeout=8.0):
    """roundEnd event naming winner_id, or snapshot top fields saying so."""
    deadline = time.time() + timeout
    last_top = {}
    while time.time() < deadline:
        pump_all(clients, 0.2)
        for c in clients:
            for m in list(c.inbox):
                if is_round_end(m) and m.get("winnerId") == winner_id:
                    c.inbox.remove(m)
                    drain_events(clients, is_round_end)  # other copies
                    return m
        # Fallback: ended-round fields riding on a snapshot/state message.
        try:
            _players, top, _raw = snapshot(observer, timeout=1.5)
            last_top = top
            state = str(top.get("roundState", "")).lower()
            if top.get("winnerId") == winner_id and state not in (
                    "", "playing", "active", "live", "play"):
                drain_events(clients, is_round_end)
                return {"type": "roundEnd", **top}
        except Exception:
            pass
    raise AssertionError(
        f"timed out waiting for roundEnd winnerId={winner_id}; "
        f"last top={last_top}")


def place(clients, observer, placements, timeout=8.0):
    """placements: [(client, pid, pos), ...]. Poll until server stored pos."""
    for client, _pid, pos in placements:
        client.send_json({"type": "state", "pos": list(pos),
                          "yaw": 0.0, "pitch": 0.0})
    pump_all(clients, 0.3)

    def pred(pl, top):
        for _client, pid, pos in placements:
            if pid not in pl:
                return False
            got = pl[pid].get("pos") or []
            if len(got) != 3 or any(abs(g - float(w)) > 0.01
                                    for g, w in zip(got, pos)):
                return False
        return True

    label = "positions " + ", ".join(str(p[2]) for p in placements)
    return poll_snapshot(observer, pred, label, timeout)


def send_hit(shooter, victim_id, weapon, distance=4):
    shooter.send_json({"type": "hit", "targetId": victim_id,
                       "weapon": weapon, "distance": distance})


def main():
    # --- progress file in a temp dir; deleted in finally --------------------
    fd, progress_path = tempfile.mkstemp(prefix="lanfps-modes-",
                                         suffix=".json")
    with os.fdopen(fd, "w") as f:
        f.write("{}")
    fd, whitelist_path = tempfile.mkstemp(prefix="lanfps-whitelist-",
                                          suffix=".json")
    with os.fdopen(fd, "w") as f:
        f.write("{}")

    env = dict(os.environ)
    env.pop("PORT", None)  # force local two-port mode, never cloud
    env["LAN_FPS_HTTP_PORT"] = str(HTTP_PORT)
    env["LAN_FPS_WS_PORT"] = str(WS_PORT)
    env["PROGRESS_FILE"] = progress_path
    env["LAN_FPS_WHITELIST_FILE"] = whitelist_path
    env["LAN_FPS_STICKS_SECONDS"] = "30"   # the sticks timed round, shortened for tests

    server = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py")],
        cwd=HERE, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    clients = []
    globals()["PUMP_OTHERS"] = clients   # poll_snapshot pumps everyone (see above)
    explode_seq = [0]

    def explode(owner_client, owner_id, kind, pos):
        explode_seq[0] += 1
        owner_client.send_json({
            "type": "explode", "pos": list(pos), "owner": owner_id,
            "kind": kind, "projId": f"modes-{kind}-{explode_seq[0]}"})

    try:
        # --- HTTP up on our alt port --------------------------------------
        page = None
        deadline = time.time() + 15
        while time.time() < deadline:
            if server.poll() is not None:
                raise RuntimeError(
                    f"server exited early:\n{server.stdout.read()}")
            try:
                with urllib.request.urlopen(
                        f"http://{HOST}:{HTTP_PORT}/", timeout=2) as r:
                    check(r.status == 200, "HTTP GET / returns 200 (alt port)")
                    page = r.read().decode()
                break
            except OSError:
                time.sleep(0.25)
        check(page is not None and "<title>LAN FPS</title>" in page,
              "alt-port page has LAN FPS title")

        def join(name, mode=None, map_=None):
            c = RawWSClient(name, port=WS_PORT)
            clients.append(c)
            msg = {"type": "join", "name": name}
            if mode:
                msg["mode"] = mode
            if map_:
                msg["map"] = map_
            c.send_json(msg)
            w = c.wait_for(lambda m: m.get("type") == "welcome",
                           f"{name} welcome", timeout=8)
            check(isinstance(w.get("id"), int), f"{name} welcome carries id")
            return c, w["id"], w

        # =====================================================================
        # 1. Normal elimination (ProgA/ProgB - names reused by persistence)
        # =====================================================================
        alice, A, _wa = join("ProgA", mode="normal", map_="depot")
        bob, B, _wb = join("ProgB", mode="normal", map_="depot")
        check(A != B, f"distinct ids ({A} vs {B})")
        wait_top(alice, "mode", "normal", timeout=5)
        wait_top(alice, "map", "depot", timeout=5)
        wait_all_fresh(alice, [A, B])

        # --- GET /status.json lobby snapshot -------------------------------
        with urllib.request.urlopen(
                f"http://{HOST}:{HTTP_PORT}/status.json", timeout=2) as r:
            check(r.status == 200, "status.json returns 200")
            check("application/json" in (r.headers.get("Content-Type") or ""),
                  "status.json is application/json")
            status = json.loads(r.read().decode())
        check(status.get("mode") == "normal" and status.get("map") == "depot",
              f"status.json mode/map (got {status.get('mode')}/{status.get('map')})")
        check(status.get("playerCount") == 2,
              f"status.json playerCount==2 (got {status.get('playerCount')})")
        check(status.get("roundState") == "playing"
              and status.get("aliveCount") == 2,
              "status.json roundState/aliveCount sane")
        names = {p.get("name") for p in status.get("players", [])}
        check({"ProgA", "ProgB"} <= names,
              f"status.json players include both names (got {names})")
        check(all(set(p) >= {"name", "hp", "alive", "kills", "wins",
                             "streak", "level"}
                  for p in status.get("players", [])),
              "status.json player entries carry the contract fields")

        # --- Normal-mode UNLOCKS: fresh player (wins 0, streak 0) ---------
        # assault (wins>=1), lmg (wins>=3) and launcher (streak>=5) are
        # all still locked: hits/explosions rejected, hp unchanged.
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        send_hit(alice, B, "assault", distance=4)
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 100,
              "unlocks: fresh assault rejected (Bob hp 100)")
        send_hit(alice, B, "lmg", distance=4)
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 100,
              "unlocks: fresh lmg rejected (Bob hp 100)")
        explode(alice, A, "launcher", [POS_B[0], POS_B[1] + 1.0, POS_B[2]])
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 100 and players[A].get("hp") == 100,
              "unlocks: fresh launcher rejected, no splash (both hp 100)")

        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        drain_events(clients, is_round_end)
        for expected in (75, 50, 25, 0):   # pistol 25/hit, 4 hits kill
            send_hit(alice, B, "pistol", distance=4)
            wait_hp(alice, B, expected)
        wait_player_field(alice, B, "alive", False, "Bob dead after 4 hits")
        wait_player_field(alice, B, "hp", 0, "Bob hp 0")

        # Respawn must be IGNORED in normal elimination.
        bob.send_json({"type": "respawn"})
        bob.pump(0.5); alice.pump(0.3)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("alive") is False,
              "normal: respawn msg ignored, Bob still dead")

        ev = wait_round_end(clients, alice, A, timeout=8)
        check(ev.get("winnerId") == A, f"roundEnd winnerId==Alice ({A})")
        if ev.get("winnerName") is not None:
            check(ev["winnerName"] == "ProgA", "roundEnd winnerName ProgA")

        wait_all_fresh(alice, [A, B], timeout=8)  # ~3s auto round reset
        players, top, _raw = snapshot(alice, timeout=5)
        check(players[A].get("wins", 0) >= 1, "Alice wins>=1 after roundEnd")
        check(players[A].get("streak") == 1,
              f"Alice streak==1 (got {players[A].get('streak')})")
        check(players[B].get("deaths", 0) >= 1, "Bob deaths>=1")

        # --- UNLOCKS after the win (Alice wins=1, streak=1) ----------------
        # assault now unlocked (25 dmg, 100->75); lmg (needs wins>=3) and
        # launcher (needs streak>=5) still rejected.
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        send_hit(alice, B, "assault", distance=4)
        wait_hp(alice, B, 75)
        check(True, "unlocks: assault accepted at wins>=1 (25 dmg -> hp 75)")
        send_hit(alice, B, "lmg", distance=4)
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 75,
              "unlocks: lmg still rejected at wins=1 (Bob hp 75)")
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        explode(alice, A, "launcher", [POS_B[0], POS_B[1] + 1.0, POS_B[2]])
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 75 and players[A].get("hp") == 100,
              "unlocks: launcher still rejected at streak=1 (hp unchanged)")

        # =====================================================================
        # 5 (done early, right after the win). Persistence on rejoin.
        # =====================================================================
        alice.close(); clients.remove(alice)
        alice, A, welcome2 = join("proga")  # lowercase: keyed case-insens.
        profile = welcome2.get("myProfile") or welcome2.get("profile")
        if isinstance(profile, dict) and profile:
            check(profile.get("wins", 0) >= 1,
                  f"welcome myProfile wins>=1 (got {profile.get('wins')})")
            check(profile.get("streak", 0) >= 1,
                  f"welcome myProfile streak>=1 (got {profile.get('streak')})")
        players, top, _raw = poll_snapshot(
            alice,
            lambda pl, tp: A in pl and B in pl
            and pl[A].get("wins", 0) >= 1 and pl[A].get("streak", 0) >= 1,
            "rejoined proga: wins>=1 and streak>=1 restored", timeout=8)
        check(players[A]["wins"] >= 1 and players[A]["streak"] >= 1,
              f"persistence: wins={players[A]['wins']} streak="
              f"{players[A]['streak']} restored for 'proga'")
        check(players[A].get("level", 1) >= 1, "persistence: level>=1")

        # Clean round for GunGame (also absorbs any disconnect side-effect).
        alice.send_json({"type": "setMode", "mode": "normal"})
        wait_all_fresh(alice, [A, B], timeout=8)

        # =====================================================================
        # 2. GunGame ladder + ladder-only weapon validation
        # =====================================================================
        alice.send_json({"type": "setMode", "mode": "gungame"})
        wait_top(alice, "mode", "gungame", timeout=8)
        wait_all_fresh(alice, [A, B], timeout=8)
        wait_player_field(alice, A, "gunIndex", 0, "Alice gunIndex 0")
        wait_player_field(alice, B, "gunIndex", 0, "Bob gunIndex 0")

        # Alice (pistol, ladder 0) kills Bob -> Alice advances, Bob demotes.
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        for expected in (75, 50, 25, 0):
            send_hit(alice, B, "pistol", distance=4)
            wait_hp(alice, B, expected)
        wait_player_field(alice, B, "alive", False, "gungame: Bob dead")
        wait_player_field(alice, A, "gunIndex", 1,
                          "gungame: killer advanced to ladder 1 (smg)")

        # Respawn IS allowed in gungame.
        bob.send_json({"type": "respawn"})
        wait_all_fresh(alice, [A, B], timeout=8)
        wait_player_field(alice, B, "gunIndex", 0,
                          "gungame: Bob still ladder 0 after respawn")

        # Bob (pistol) kills Alice -> Bob advances, but a GUN death does
        # NOT demote Alice (current rule: only a melee kill demotes).
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        for expected in (75, 50, 25, 0):
            send_hit(bob, A, "pistol", distance=4)
            wait_hp(alice, A, expected)
        wait_player_field(alice, A, "alive", False, "gungame: Alice dead")
        wait_player_field(alice, B, "gunIndex", 1,
                          "gungame: Bob advanced to ladder 1 (smg)")
        wait_player_field(alice, A, "gunIndex", 1,
                          "gungame: pistol death does NOT demote Alice (still ladder 1)")

        alice.send_json({"type": "respawn"})
        wait_all_fresh(alice, [A, B], timeout=8)
        wait_player_field(alice, A, "gunIndex", 1,
                          "gungame: respawn preserves Alice ladder 1")

        # A MELEE kill DOES demote (and melee is one-tap in gungame):
        # Bob melee -> Alice demoted 1->0, Bob advances 1->2.
        place(clients, alice, [(alice, A, [0, 0.5, 30]), (bob, B, [0, 0.5, 28])])
        bob.send_json({"type": "melee", "targetId": A})
        wait_player_field(alice, A, "alive", False, "gungame: melee one-tap kill")
        wait_player_field(alice, A, "gunIndex", 0,
                          "gungame: melee victim demoted to ladder 0")
        wait_player_field(alice, B, "gunIndex", 2,
                          "gungame: melee killer advanced to ladder 2 (shotgun)")

        alice.send_json({"type": "respawn"})
        wait_all_fresh(alice, [A, B], timeout=8)

        # Wrong-ladder weapon rejected; correct ladder weapon deals damage.
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        send_hit(alice, B, "smg", distance=4)      # Alice is ladder 0: wrong
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 100,
              "gungame: smg from ladder-0 player rejected (Bob hp 100)")
        bob.send_json({"type": "hit", "targetId": A, "weapon": "shotgun",
                       "pellets": [6] * 8})          # Bob ladder 2: 8x8=64 dmg
        wait_hp(alice, A, 36)

        # Thrown grenades ARE available in gungame now (refilled to 3 on
        # each kill): the spawn is relayed, the count decrements, and a
        # centre thrown explosion deals its usual 70.
        alice.send_json({"type": "projectile", "kind": "thrown",
                         "id": "gg-thrown-1", "pos": [0, 2, 20],
                         "vel": [1, 1, 0], "owner": A})
        relayed = bob.wait_for(
            lambda m: m.get("type") == "projectile" and m.get("id") == "gg-thrown-1",
            "gungame: Bob receives Alice thrown projectile", timeout=8)
        check(relayed.get("owner") == A,
              "gungame: thrown projectile relayed with server-set owner")
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[A].get("grenades") == 2,
              f"gungame: thrown spawn decrements grenades 3->2 "
              f"(got {players[A].get('grenades')})")
        explode(alice, A, "thrown", [POS_B[0], POS_B[1] + 1.0, POS_B[2]])
        wait_hp(alice, B, 30)

        # =====================================================================
        # 3. Sticks: ammo pools + rate limits, instant respawn, scoring,
        #    first to 10 points wins (3 players; no elimination now)
        # =====================================================================
        carol, C, _wc = join("ModesC")
        alice.send_json({"type": "setMode", "mode": "sticks"})
        wait_top(alice, "mode", "sticks", timeout=8)
        wait_all_fresh(alice, [A, B, C], timeout=8)
        place(clients, alice,
              [(alice, A, POS_A), (bob, B, POS_B), (carol, C, POS_C)])
        drain_events(clients, is_round_end)

        def sticks_spawn(client, owner_id, kind, proj_id):
            client.send_json({"type": "projectile", "kind": kind,
                              "id": proj_id, "pos": [0, 2, 20],
                              "vel": [1, 0, 0], "owner": owner_id})

        def proj_relayed(proj_id):
            return bob.wait_for(
                lambda m: m.get("type") == "projectile" and m.get("id") == proj_id,
                f"Bob receives sticks projectile {proj_id}", timeout=5)

        def proj_leaked(proj_id):
            # Pump EVERYONE (not just Bob): an unpumped client's socket
            # buffer fills with 20Hz snapshots and blocks the server's
            # snapshot broadcast thread for all players.
            pump_all(clients, 0.6)
            return [m for m in bob.inbox
                    if m.get("type") == "projectile" and m.get("id") == proj_id]

        def ammo_of(owner_id, kind):
            pl, _tp, _rw = snapshot(alice, timeout=5)
            return (pl[owner_id].get("sticksAmmo") or {}).get(kind)

        # --- ammo pools: ballistic 3 @ >=0.5s, crossbow 4 @ >=1.0s --------
        # (rapid re-sends go out immediately after the relay lands, well
        # inside the rate windows; accepted spawns decrement the pool)
        sticks_spawn(alice, A, "ballistic", "st-ball-1")
        proj_relayed("st-ball-1")
        sticks_spawn(alice, A, "ballistic", "st-ball-2")   # rapid: rejected
        check(not proj_leaked("st-ball-2"),
              "sticks ammo: rapid 2nd ballistic rejected (not relayed)")
        check(ammo_of(A, "ballistic") == 2,
              "sticks ammo: ballistic pool 3->2 on accept, unchanged on reject")

        sticks_spawn(alice, A, "crossbow", "st-xbow-1")
        proj_relayed("st-xbow-1")
        sticks_spawn(alice, A, "crossbow", "st-xbow-rapid")  # rapid: rejected
        check(not proj_leaked("st-xbow-rapid"),
              "sticks ammo: rapid 2nd crossbow rejected (not relayed)")
        check(ammo_of(A, "crossbow") == 3,
              "sticks ammo: crossbow pool 4->3 on accept, unchanged on reject")

        # Drain the remaining crossbow pool with spaced legal spawns,
        # then a 5th (after the interval) is rejected on the empty pool.
        for n in (2, 3, 4):
            time.sleep(1.05)
            pump_all(clients, 0.2)  # keep Carol's socket drained (see above)
            sticks_spawn(alice, A, "crossbow", f"st-xbow-{n}")
            proj_relayed(f"st-xbow-{n}")
            pump_all(clients, 0.2)
        check(ammo_of(A, "crossbow") == 0,
              "sticks ammo: crossbow pool empties after 4 accepted spawns")
        time.sleep(1.05)
        sticks_spawn(alice, A, "crossbow", "st-xbow-5")
        check(not proj_leaked("st-xbow-5"),
              "sticks ammo: 5th crossbow rejected (pool empty, not relayed)")
        check(ammo_of(A, "crossbow") == 0,
              "sticks ammo: rejected spawn does not drive pool negative")

        # --- scoring + instant respawn (no elimination, no round reset) ---
        # Specials are one-tap (flat 100 within 0.8m on detonation);
        # blasts sit on body centres (pos+1y) so a single explode kills.
        _pl0, top0, _rw0 = snapshot(alice, timeout=5)
        round0 = top0.get("roundNum")

        # Alice crossbows Bob: dead, score +1. Bob respawns instantly.
        explode(alice, A, "crossbow", [POS_B[0], POS_B[1] + 1.0, POS_B[2]])
        wait_player_field(alice, B, "alive", False, "sticks: Bob dead (crossbow)")
        wait_player_field(alice, A, "score", 1, "sticks: crossbow kill +1")
        bob.send_json({"type": "respawn"})
        wait_all_fresh(alice, [A, B, C], timeout=8)
        _pl1, top1, _rw1 = snapshot(alice, timeout=5)
        check(top1.get("roundNum") == round0 and top1.get("roundState") == "playing",
              "sticks: respawn accepted instantly, same round (no reset)")
        place(clients, alice, [(bob, B, POS_B)])

        # Alice ballistics Bob: +2 -> score 3. Bob respawns again.
        explode(alice, A, "ballistic", [POS_B[0], POS_B[1] + 1.0, POS_B[2]])
        wait_player_field(alice, B, "alive", False, "sticks: Bob dead (ballistic)")
        wait_player_field(alice, A, "score", 3, "sticks: ballistic kill +2 (score 3)")
        bob.send_json({"type": "respawn"})
        wait_all_fresh(alice, [A, B, C], timeout=8)
        place(clients, alice, [(bob, B, POS_B)])

        # Carol tomahawks Alice at full hp: Carol +1, Alice's score wiped.
        explode(carol, C, "tomahawk", [POS_A[0], POS_A[1] + 1.0, POS_A[2]])
        wait_player_field(alice, A, "alive", False, "sticks: Alice dead (tomahawk)")
        wait_player_field(alice, A, "score", 0,
                          "sticks: tomahawk victim score reset to 0")
        wait_player_field(alice, C, "score", 1, "sticks: tomahawk kill +1")
        alice.send_json({"type": "respawn"})
        wait_all_fresh(alice, [A, B, C], timeout=8)
        place(clients, alice, [(alice, A, POS_A)])

        # --- timed round: most round-kills at the buzzer wins ---------------
        alice.send_json({"type": "setMode", "mode": "sticks"})
        wait_all_fresh(alice, [A, B, C], timeout=8)
        players, top, _raw = snapshot(alice, timeout=5)
        check(isinstance(top.get("roundTimeLeft"), int),
              f"sticks: roundTimeLeft ticking (got {top.get('roundTimeLeft')})")
        place(clients, alice,
              [(alice, A, POS_A), (bob, B, POS_B), (carol, C, POS_C)])
        for i in (1, 2):
            explode(alice, A, "ballistic", [POS_B[0], POS_B[1] + 1.0, POS_B[2]])
            wait_player_field(alice, B, "alive", False,
                              f"sticks timed drive: Bob down #{i}")
            wait_player_field(alice, A, "roundKills", i,
                              f"sticks timed drive: Alice roundKills {i}")
            if i < 2:
                bob.send_json({"type": "respawn"})
                wait_all_fresh(alice, [A, B, C], timeout=8)
                place(clients, alice, [(bob, B, POS_B)])
        ev = wait_round_end(clients, alice, A, timeout=40)
        check(ev.get("winnerId") == A,
              f"sticks most-kills-at-buzzer roundEnd winnerId==Alice ({A})")

        wait_all_fresh(alice, [A, B, C], timeout=8)  # ~3s auto-reset
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[A].get("score") == 0 and players[C].get("score") == 0,
              "sticks: auto-reset zeroes scores")
        check((players[A].get("sticksAmmo") or {}).get("crossbow") == 4,
              "sticks: ammo pools refill on round reset")
        carol.close(); clients.remove(carol)
        alice.pump(0.5)
        poll_snapshot(alice, lambda pl, tp: C not in pl,
                      "Carol removed after disconnect", timeout=5)
        wait_all_fresh(alice, [A, B], timeout=8)

        # =====================================================================
        # 4. Heals (depot): +50 cap 100, rejected when full / far away
        # =====================================================================
        alice.send_json({"type": "setMode", "mode": "normal"})
        wait_top(alice, "mode", "normal", timeout=8)
        alice.send_json({"type": "setMap", "map": "depot"})
        wait_top(alice, "map", "depot", timeout=8)
        wait_all_fresh(alice, [A, B], timeout=8)

        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        send_hit(bob, A, "pistol", distance=4)
        wait_hp(alice, A, 75)

        # Alice steps onto the centre heal point ([0,1.5,0]); stored pos
        # [0,0.5,1] is <2.2 away horizontally (and ~1.4 in 3D too).
        place(clients, alice, [(alice, A, [0, 0.5, 1])])
        drain_events(clients, lambda m: is_heal_event(m, A))
        alice.send_json({"type": "heal"})
        wait_hp(alice, A, 100)
        ev = wait_event(clients, lambda m: is_heal_event(m, A),
                        "heal event for Alice", timeout=8)
        if ev.get("hp") is not None:
            check(ev["hp"] == 100, "heal event hp==100")
        players, top, _raw = snapshot(alice, timeout=5)
        if isinstance(top.get("heals"), list):
            check(len(top["heals"]) == 3
                  and all(isinstance(h, bool) for h in top["heals"]),
                  f"top heals is 3 bools (got {top['heals']})")

        # Healing again at full HP: rejected, no event, hp unchanged.
        drain_events(clients, lambda m: is_heal_event(m, A))
        alice.send_json({"type": "heal"})
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[A].get("hp") == 100, "heal at full hp: still 100")
        check(not drain_events(clients, lambda m: is_heal_event(m, A)),
              "heal at full hp: no heal event")

        # Far-away damaged player: heal rejected (no event, hp unchanged).
        place(clients, alice, [(alice, A, POS_B), (bob, B, POS_A)])
        send_hit(alice, B, "pistol", distance=4)
        wait_hp(alice, B, 75)
        drain_events(clients, lambda m: is_heal_event(m, B))
        bob.send_json({"type": "heal"})   # Bob at z=20, far from every point
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 75, "far heal rejected: Bob hp still 75")
        check(not drain_events(clients, lambda m: is_heal_event(m, B)),
              "far heal: no heal event for Bob")

        # =====================================================================
        # 6. Map switch + canyon plateau LOS + new-gun damage (assault 25)
        # =====================================================================
        alice.send_json({"type": "setMap", "map": "canyon"})
        wait_top(alice, "map", "canyon", timeout=8)
        wait_all_fresh(alice, [A, B], timeout=8)

        # Through the plateau (scaled x[-37.5,-7.5] z[-34.5,-19.5] y[0,2]):
        # blocked. (Pre-scale pair was [-15,0.5,-26] / [-15,0.5,-11].)
        place(clients, alice,
              [(alice, A, [-22.5, 0.5, -39]), (bob, B, [-22.5, 0.5, -16.5])])
        send_hit(alice, B, "pistol", distance=23)
        pump_all(clients, 0.8)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("hp") == 100,
              "canyon: pistol through plateau blocked (Bob hp 100)")

        # Open south ground: assault 25 -> 75, then pistol 25 -> 50.
        # (Assault is unlocked: Alice kept her wins>=1 from scenario 1.)
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        send_hit(alice, B, "assault", distance=4)
        wait_hp(alice, B, 75)
        send_hit(alice, B, "pistol", distance=4)
        wait_hp(alice, B, 50)

        # =====================================================================
        # 7. Headshots: pistol x2 (25->50), shotgun pelletHeads, sniper x2
        # =====================================================================
        alice.send_json({"type": "setMode", "mode": "normal"})
        wait_all_fresh(alice, [A, B], timeout=8)
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol",
                         "distance": 4, "headshot": True})
        wait_hp(alice, B, 62)
        check(True, "headshot: pistol headshot deals 38 (25x1.5, 100->62)")

        # One head pellet @3m (13x1.5) + seven body pellets (7x13) = ~110:
        # kills Bob from hp 50 and ends the normal round (Alice wins).
        alice.send_json({"type": "hit", "targetId": B, "weapon": "shotgun",
                         "pellets": [3] * 8,
                         "pelletHeads": [True] + [False] * 7})
        wait_player_field(alice, B, "alive", False,
                          "headshot: pelletHeads shotgun kills Bob")
        wait_player_field(alice, B, "hp", 0, "headshot: Bob hp 0")
        wait_round_end(clients, alice, A, timeout=8)
        wait_all_fresh(alice, [A, B], timeout=8)

        # Sniper headshot from full: 75x1.5 = 112 -> one-tap kill.
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        time.sleep(0.8)  # clear the 0.7s sniper rate slot (first use anyway)
        alice.send_json({"type": "hit", "targetId": B, "weapon": "sniper",
                         "distance": 4, "headshot": True})
        wait_player_field(alice, B, "alive", False,
                          "headshot: sniper headshot kills from full")
        wait_player_field(alice, B, "hp", 0, "headshot: Bob hp 0 (112 dmg)")

        # =====================================================================
        # 8. Chat, admin auth/commands and the NUKE (normal/depot fresh start)
        # =====================================================================
        alice.send_json({"type": "setMode", "mode": "normal"})
        wait_all_fresh(alice, [A, B], timeout=8)
        alice.send_json({"type": "setMap", "map": "depot"})
        wait_all_fresh(alice, [A, B], timeout=8)
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])

        def is_chat(m):
            return isinstance(m, dict) and m.get("type") == "event" \
                and m.get("event") == "chat"

        def wait_syschat(client, needle, label, timeout=8):
            return client.wait_for(
                lambda m: is_chat(m) and m.get("name") == "SERVER"
                and needle in str(m.get("text", "")),
                label, timeout=timeout)

        def chat_cmd(client, text, needle, label):
            # Clear the sender's 0.5s chat rate slot while PUMPING everyone
            # (a bare sleep lets an unpumped client's buffer fill with 20Hz
            # snapshots and blocks the server's snapshot broadcast).
            pump_all(clients, 0.55)
            client.send_json({"type": "chat", "text": text})
            return wait_syschat(client, needle, label)

        # Plain chat reaches other players with sender name/id/admin flag.
        alice.send_json({"type": "chat", "text": "hello chat"})
        ev = bob.wait_for(lambda m: is_chat(m) and m.get("text") == "hello chat",
                          "Bob receives Alice chat", timeout=8)
        check(ev.get("name") in ("ProgA", "proga") and ev.get("id") == A
              and ev.get("admin") is False,
              f"chat event carries sender name/id/admin (got {ev})")
        drain_events(clients, lambda m: is_chat(m) and m.get("text") == "hello chat")

        # Whitespace-only chat is ignored (no broadcast).
        time.sleep(0.55)
        alice.send_json({"type": "chat", "text": "   "})
        bob.pump(0.6)
        check(not [m for m in bob.inbox if is_chat(m) and not str(m.get("text", "")).strip()],
              "chat: whitespace-only message ignored")

        # --- admin auth ------------------------------------------------------
        chris, AD, _wadmin = join("CHRISadmin")
        wait_player_field(alice, AD, "name", "Chris", "admin client joined (displays as Chris)")

        # Non-admin slash commands are SILENT (no SERVER reply at all).
        pump_all(clients, 0.55)
        _srv_before = [m for m in chris.inbox if is_chat(m) and m.get("name") == "SERVER"]
        chris.send_json({"type": "chat", "text": "/setstreak 9"})
        pump_all(clients, 0.8)
        _srv_after = [m for m in chris.inbox if is_chat(m) and m.get("name") == "SERVER"]
        check(len(_srv_after) <= len(_srv_before),
              "admin auth: pre-auth /setstreak is silent (no SERVER reply)")
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[AD].get("streak", 0) == 0 and players[AD].get("admin") is False,
              "admin auth: pre-auth /setstreak denied, streak still 0")
        pump_all(clients, 0.55)
        _srv_before = [m for m in chris.inbox if is_chat(m) and m.get("name") == "SERVER"]
        chris.send_json({"type": "chat", "text": "/"})
        pump_all(clients, 0.8)
        _srv_after = [m for m in chris.inbox if is_chat(m) and m.get("name") == "SERVER"]
        check(len(_srv_after) <= len(_srv_before),
              "admin auth: bare / from non-admin is silent (no SERVER reply)")

        # /admin from a non-admin join name is SILENT (no reply at all).
        pump_all(clients, 0.55)
        _srv_before = [m for m in alice.inbox if is_chat(m) and m.get("name") == "SERVER"]
        alice.send_json({"type": "chat", "text": "/admin 5038"})
        pump_all(clients, 0.8)
        _srv_after = [m for m in alice.inbox if is_chat(m) and m.get("name") == "SERVER"]
        check(len(_srv_after) <= len(_srv_before),
              "admin auth: /admin from non-admin name is silent (no SERVER reply)")

        # Wrong password is SILENT too; the right one (5038) unlocks.
        pump_all(clients, 0.55)
        _srv_before = [m for m in chris.inbox if is_chat(m) and m.get("name") == "SERVER"]
        chris.send_json({"type": "chat", "text": "/admin 0000"})
        pump_all(clients, 0.8)
        _srv_after = [m for m in chris.inbox if is_chat(m) and m.get("name") == "SERVER"]
        check(len(_srv_after) <= len(_srv_before),
              "admin auth: wrong password is silent (no SERVER reply)")
        chat_cmd(chris, "/admin 5038", "Admin unlocked", "admin password 5038 accepted")
        wait_player_field(alice, AD, "admin", True, "admin flag in snapshot")
        wait_player_field(alice, AD, "name", "Chris", "CHRISadmin displays as Chris")

        ev = chat_cmd(chris, "/help", "/resetpoints", "/help lists commands")
        check("/kick" in str(ev.get("text", "")), "/help output lists /kick too")
        check("5038" in str(ev.get("text", "")) and "0035" not in str(ev.get("text", "")),
              "/help shows the new /admin 5038 password (not 0035)")
        chat_cmd(chris, "/bogus", "Unknown command. /help", "unknown command reply")
        pump_all(clients, 0.55)
        _srv_before = [m for m in alice.inbox if is_chat(m) and m.get("name") == "SERVER"]
        alice.send_json({"type": "chat", "text": "/bogus"})
        pump_all(clients, 0.8)
        _srv_after = [m for m in alice.inbox if is_chat(m) and m.get("name") == "SERVER"]
        check(len(_srv_after) <= len(_srv_before),
              "non-admin unknown command is silent (no SERVER reply)")

        # --- join gates: whitelist + PIN (admin still connected) -------------
        def join_attempt(name_, pin=None):
            c = RawWSClient(name_, port=WS_PORT)
            clients.append(c)
            jmsg = {"type": "join", "name": name_}
            if pin is not None:
                jmsg["pin"] = pin
            c.send_json(jmsg)
            verdict = c.wait_for(
                lambda m: m.get("type") in ("welcome", "denied"),
                f"{name_} join verdict", timeout=8)
            return c, verdict

        def drop_temp(c):
            if c in clients:
                clients.remove(c)
            try:
                c.close()
            except Exception:
                pass

        chat_cmd(chris, "/whitelist add GateUser", "added",
                 "/whitelist add confirm")
        chat_cmd(chris, "/whitelist", "gateuser", "/whitelist lists members")
        # Duplicate username: a second join as an in-use name is denied.
        tc, verdict = join_attempt("proga")
        check(verdict.get("type") == "denied"
              and "already in use" in str(verdict.get("reason", "")),
              f"gates: duplicate username denied (got {verdict})")
        drop_temp(tc)
        chat_cmd(chris, "/whitelist add ProgA", "added", "/whitelist add ProgA (survives enforcement)")
        chat_cmd(chris, "/whitelist add ProgB", "added", "/whitelist add ProgB (survives enforcement)")
        tc, _verdict = join_attempt("GateTemp")
        check(_verdict.get("type") == "welcome", "gates: unlisted GateTemp joins while whitelist off")
        chat_cmd(chris, "/whitelist on", "Whitelist ON", "/whitelist on broadcast")
        poll_snapshot(alice,
                      lambda pl, tp: all(p.get("name") != "GateTemp" for p in pl.values()),
                      "GateTemp kicked when whitelist turned on", timeout=5)
        check(True, "gates: /whitelist on kicks unlisted players immediately")
        drop_temp(tc)
        tc, verdict = join_attempt("GateCrash")
        drop_temp(tc)
        check(verdict.get("type") == "denied"
              and "whitelist only" in str(verdict.get("reason", "")).lower(),
              f"gates: unlisted GateCrash denied by whitelist (got {verdict})")
        pump_all(clients, 0.3)
        players, _top, _raw = snapshot(alice, timeout=5)
        check(all(p.get("name") != "GateCrash" for p in players.values()),
              "gates: denied GateCrash never entered the snapshot")

        tc, verdict = join_attempt("GateUser")
        check(verdict.get("type") == "welcome",
              "gates: listed GateUser joins while whitelist on")
        chat_cmd(chris, "/whitelist remove GateUser", "removed",
                 "/whitelist remove confirm")
        poll_snapshot(alice,
                      lambda pl, tp: all(p.get("name") != "GateUser" for p in pl.values()),
                      "GateUser kicked on remove while online", timeout=5)
        check(True, "gates: removing a whitelisted player kicks them immediately")
        drop_temp(tc)
        tc, verdict = join_attempt("GateUser")
        drop_temp(tc)
        check(verdict.get("type") == "denied",
              "gates: removed GateUser denied on rejoin")

        chat_cmd(chris, "/whitelist off", "Whitelist OFF", "/whitelist off broadcast")
        tc, verdict = join_attempt("GateUser")
        check(verdict.get("type") == "welcome",
              "gates: GateUser joins again once whitelist is off")
        drop_temp(tc)

        # PIN gate (default code 0000, whitelist now off).
        chat_cmd(chris, "/pin on", "Room PIN ON", "/pin on broadcast")
        tc, verdict = join_attempt("PinNew")
        drop_temp(tc)
        check(verdict.get("type") == "denied"
              and "Wrong PIN" in str(verdict.get("reason", "")),
              "gates: join without PIN denied")
        tc, verdict = join_attempt("PinNew", pin="9999")
        drop_temp(tc)
        check(verdict.get("type") == "denied", "gates: join with wrong PIN denied")
        tc, verdict = join_attempt("PinNew", pin="0000")
        check(verdict.get("type") == "welcome",
              "gates: join with default PIN 0000 accepted")
        drop_temp(tc)

        ev = chat_cmd(chris, "/pin set 1234", "Room PIN updated", "/pin set confirm")
        check("1234" not in str(ev.get("text", "")),
              "gates: /pin set reply does not echo the code")
        tc, verdict = join_attempt("PinNew", pin="0000")
        drop_temp(tc)
        check(verdict.get("type") == "denied",
              "gates: old PIN 0000 denied after /pin set 1234")
        tc, verdict = join_attempt("PinNew", pin="1234")
        check(verdict.get("type") == "welcome", "gates: new PIN 1234 accepted")
        drop_temp(tc)

        # Admin-name bypass: both gates on; the first admin leaves, then a
        # fresh CHRISadmin join still gets in (a simultaneous second
        # CHRISadmin would be a duplicate username). Re-auth the new session.
        chat_cmd(chris, "/whitelist on", "Whitelist ON", "/whitelist on for bypass test")
        _old_chris, _old_ad = chris, AD
        clients.remove(_old_chris)
        _old_chris.close()
        poll_snapshot(alice, lambda pl, tp: _old_ad not in pl,
                      "first admin gone before bypass rejoin", timeout=5)
        tc, verdict = join_attempt("CHRISadmin")
        check(verdict.get("type") == "welcome",
              "gates: CHRISadmin name bypasses PIN+whitelist")
        chris, AD, _wadmin2 = tc, verdict["id"], verdict
        chat_cmd(chris, "/admin 5038", "Admin unlocked", "re-auth after bypass rejoin")
        chat_cmd(chris, "/pin off", "Room PIN OFF", "/pin off broadcast")
        chat_cmd(chris, "/whitelist off", "Whitelist OFF", "/whitelist off cleanup")

        # /healall: damage Alice, admin heals everyone alive back to 100.
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        send_hit(bob, A, "pistol", distance=4)
        wait_hp(alice, A, 75)
        chat_cmd(chris, "/healall", "Healed all", "/healall reply")
        wait_hp(alice, A, 100)

        # /kick: a throwaway player is removed and hears the SERVER line.
        kickme, KM, _wkm = join("KickMe")
        wait_player_field(alice, KM, "name", "KickMe", "KickMe joined")
        chat_cmd(chris, "/kick kickme", "was kicked by admin", "/kick broadcast")
        poll_snapshot(alice, lambda pl, tp: KM not in pl,
                      "kicked player removed from snapshot", timeout=5)
        check(True, "/kick: KickMe gone from snapshots after admin kick")
        clients.remove(kickme)
        try:
            kickme.close()
        except Exception:
            pass

        # --- /resetpoints in gungame (scores + gunIndex zeroed) --------------
        pump_all(clients, 0.55)
        chris.send_json({"type": "chat", "text": "/setmode gungame"})
        wait_top(alice, "mode", "gungame", timeout=8)
        wait_all_fresh(alice, [A, B, AD], timeout=8)
        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        for expected in (75, 50, 25, 0):
            send_hit(alice, B, "pistol", distance=4)
            wait_hp(alice, B, expected)
            pump_all(clients, 0.2)  # keep the admin client's socket drained
        wait_player_field(alice, A, "gunIndex", 1, "gungame: Alice advanced before resetpoints")
        bob.send_json({"type": "respawn"})
        wait_all_fresh(alice, [A, B, AD], timeout=8)
        chat_cmd(chris, "/resetpoints", "Points reset by admin",
                 "/resetpoints broadcast")
        wait_player_field(alice, A, "gunIndex", 0,
                          "/resetpoints: Alice gunIndex back to 0 in gungame")
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[A].get("score", 0) == 0, "/resetpoints: scores zeroed")

        # --- NUKE flow (normal): setstreak 9 Alice, denied early use, ------
        #     admin leaves, Alice's round win grants the nuke at streak 10.
        pump_all(clients, 0.55)
        chris.send_json({"type": "chat", "text": "/setmode normal"})
        wait_top(alice, "mode", "normal", timeout=8)
        wait_all_fresh(alice, [A, B, AD], timeout=8)

        chat_cmd(chris, "/setstreak 9 ProgA", "Streak set to 9",
                 "/setstreak with target name")
        wait_player_field(alice, A, "streak", 9, "Alice streak set to 9 by admin")

        # Not earned yet: using the nuke is denied by SERVER chat.
        alice.send_json({"type": "nuke"})
        wait_syschat(alice, "No nuke ready", "early nuke use denied", timeout=5)
        players, top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("alive") is True and top.get("roundState") == "playing",
              "nuke denied pre-grant: Bob alive, round still playing")
        check(players[A].get("nukeReady") is False, "nukeReady false before grant")

        # /resetprogress wipes Bob's saved + live stats.
        chat_cmd(chris, "/resetprogress ProgB", "Progress reset for ProgB",
                 "/resetprogress reply")
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[B].get("kills", 99) == 0 and players[B].get("xp", 99) == 0
              and players[B].get("wins", 99) == 0,
              "resetprogress: Bob live kills/xp/wins zeroed")

        # Admin leaves; Alice wins the round with Bob -> streak 10 grant.
        chris.close(); clients.remove(chris)
        alice.pump(0.5)
        poll_snapshot(alice, lambda pl, tp: AD not in pl,
                      "admin removed after disconnect", timeout=5)

        place(clients, alice, [(alice, A, POS_A), (bob, B, POS_B)])
        drain_events(clients, is_round_end)
        for expected in (75, 50, 25, 0):
            send_hit(alice, B, "pistol", distance=4)
            wait_hp(alice, B, expected)
        wait_player_field(alice, A, "streak", 10, "Alice streak 10 after round win")
        wait_player_field(alice, A, "nukeReady", True,
                          "NUKE granted at streak 10 (nukeReady in snapshot)")
        ev = wait_round_end(clients, alice, A, timeout=8)
        check(ev.get("nukeGrant") is True,
              f"roundEnd event flags nukeGrant (got {ev.get('nukeGrant')})")
        players, _top, _raw = snapshot(alice, timeout=5)
        check((players[A].get("nuke") or {}).get("normal") is True,
              "snapshot nuke dict: normal=True after grant")

        # The grant landed on a roundEnd; the nuke is spent in the NEXT
        # round (auto-reset first) and round resets must not clear it.
        wait_all_fresh(alice, [A, B], timeout=8)
        wait_player_field(alice, A, "nukeReady", True,
                          "nuke survives the round reset (still ready)")

        # Alice spends the nuke: instant roundEnd win flagged nuke=True.
        alice.send_json({"type": "nuke"})
        ev = wait_round_end(clients, alice, A, timeout=8)
        check(ev.get("nuke") is True,
              f"nuke use roundEnd flagged nuke=True (got {ev.get('nuke')})")
        wait_player_field(alice, A, "nukeReady", False, "nuke consumed (nukeReady false)")

        wait_all_fresh(alice, [A, B], timeout=8)  # auto-reset after nuke win
        players, _top, _raw = snapshot(alice, timeout=5)
        check(players[A].get("nukeReady") is False,
              "nuke stays consumed across the round reset")

        print("\nALL MODES TESTS PASSED", flush=True)
        return 0
    finally:
        for c in clients:
            try:
                c.close()
            except Exception:
                pass
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)
        try:
            os.unlink(progress_path)
        except OSError:
            pass
        try:
            os.unlink(whitelist_path)
        except OSError:
            pass
        print("Modes test server stopped; temp progress file deleted.",
              flush=True)


if __name__ == "__main__":
    sys.exit(main())
