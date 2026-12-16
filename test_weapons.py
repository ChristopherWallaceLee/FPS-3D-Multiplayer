#!/usr/bin/env python3
"""
Weapons/protocol test suite for server.py (raw-socket, stdlib only).

Covers the server-authoritative weapon rules (current balance):
  pistol 25/hit (client-sent damage ignored), shotgun per-pellet falloff,
  sniper 75/hit body (headshot x2 one-taps), launcher (100, r=7.0,
  streak>=5 unlock) + thrown-grenade explosion AoE falloff and
  self-damage, the 3-grenade limit + respawn reset, melee
  range/cooldown validation, the `weapon` field in player snapshots,
  and server line-of-sight validation (hits/explosions/melee through
  warehouse walls rejected, max-range checks).

Run like the other test (starts its own server subprocess, stops it after):
  python test_weapons.py
Ports default to 8000/8765; override with LAN_FPS_HTTP_PORT /
LAN_FPS_WS_PORT env vars if those are taken on the test machine.
"""

import os
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_two_clients import RawWSClient, check, by_id, HOST, HTTP_PORT, HERE  # noqa: E402


def main():
    server = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py")],
        cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    clients = []
    try:
        # --- HTTP up, and the served page knows about the weapons ----------
        page = None
        for _ in range(50):
            if server.poll() is not None:
                raise RuntimeError(f"server exited early:\n{server.stdout.read()}")
            try:
                with urllib.request.urlopen(f"http://{HOST}:{HTTP_PORT}/", timeout=2) as r:
                    check(r.status == 200, "HTTP GET / returns 200")
                    page = r.read().decode()
                break
            except OSError:
                time.sleep(0.2)
        check(page is not None and "<title>LAN FPS</title>" in page, "page title is LAN FPS")
        for word in ("shotgun", "sniper", "launcher", "throwGrenade", "tryMelee"):
            check(word in page, f"index.html mentions {word}")

        alice = RawWSClient("Alice"); clients.append(alice)
        bob = RawWSClient("Bob"); clients.append(bob)
        alice.send_json({"type": "join", "name": "Alice"})
        bob.send_json({"type": "join", "name": "Bob"})
        A = alice.wait_for(lambda m: m.get("type") == "welcome", "Alice welcome")["id"]
        B = bob.wait_for(lambda m: m.get("type") == "welcome", "Bob welcome")["id"]

        def snap():
            return alice.latest_players(timeout=5)

        def place(pa, pb):
            alice.send_json({"type": "state", "pos": pa, "yaw": 0.0, "pitch": 0.0})
            bob.send_json({"type": "state", "pos": pb, "yaw": 0.0, "pitch": 0.0})
            alice.pump(0.35); bob.pump(0.35)  # drain Bob too: snapshots are 20Hz
            players = snap()
            check(by_id(players, A)["pos"] == [float(x) for x in pa], f"Alice placed at {pa}")
            check(by_id(players, B)["pos"] == [float(x) for x in pb], f"Bob placed at {pb}")
            return players

        def respawn(client, label):
            # Normal mode is elimination: a manual respawn is ignored and the
            # server auto-resets the round (~3s) once one player is left alive.
            # Poll until the named player is back alive at full HP.
            pid = A if client is alice else B
            deadline = time.time() + 15
            while time.time() < deadline:
                alice.pump(0.25); bob.pump(0.25)  # keep both sockets drained
                players = snap()
                p = by_id(players, pid)
                if p["alive"] and p["hp"] == 100:
                    check(isinstance(p.get("pos"), list), f"{label} back in round after reset")
                    return players
            raise AssertionError(f"{label} never came back after round reset")

        def take_event(client, kind, victim=None):
            client.pump(0.3)
            for m in list(client.inbox):
                if m.get("type") == "event" and m.get("event") == kind and \
                        (victim is None or m.get("victim") == victim):
                    client.inbox.remove(m)
                    return m
            return None

        players = snap()
        check(by_id(players, A)["weapon"] == "pistol" and by_id(players, A)["grenades"] == 3,
              "snapshot starts: weapon=pistol, grenades=3")

        # --- weapon switch is broadcast in snapshots -------------------------
        alice.send_json({"type": "weapon", "weapon": "shotgun"})
        players = snap()
        check(by_id(players, A)["weapon"] == "shotgun", "weapon field updates to shotgun")
        alice.send_json({"type": "weapon", "weapon": "pistol"})
        players = snap()
        check(by_id(players, A)["weapon"] == "pistol", "weapon field updates back to pistol")

        # --- pistol: 25/hit, client-claimed damage ignored, 4 hits kill -----
        place([0, 0, 0], [5, 0, 0])
        alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol",
                         "distance": 5, "damage": 9999})   # lying client!
        players = snap()
        check(by_id(players, B)["hp"] == 75, "pistol hit 1: hp 75 (server 25, not client's 9999)")
        for expected in (50, 25, 0):
            alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol", "distance": 5})
            players = snap()
            check(by_id(players, B)["hp"] == expected, f"pistol hit: hp {expected}")
        check(by_id(players, B)["alive"] is False, "pistol: Bob dead after 4 hits (25x4=100)")
        check(take_event(bob, "death", B) is not None, "pistol kill death event received by Bob")
        players = respawn(bob, "Bob")
        check(by_id(players, B)["hp"] == 100 and by_id(players, B)["alive"], "Bob respawned at 100hp")

        # --- shotgun close: 8 pellets at 3m = 8x13 = 104 -> kill --------------
        alice.send_json({"type": "weapon", "weapon": "shotgun"})
        snap()
        place([0, 0, 0], [3, 1 + 0, 0])  # positions only matter for melee/explosions here
        alice.send_json({"type": "hit", "targetId": B, "weapon": "shotgun",
                         "pellets": [3] * 8})
        players = snap()
        check(by_id(players, B)["hp"] == 0 and by_id(players, B)["alive"] is False,
              "shotgun close: 8 pellets @3m deal 104 -> Bob dead")
        players = respawn(bob, "Bob")

        # --- sniper: 75 body shot; headshot x2 (150) = ONE-shot kill ----------
        alice.send_json({"type": "weapon", "weapon": "sniper"})
        snap()
        place([0, 0, 0], [20, 0, 0])
        alice.send_json({"type": "hit", "targetId": B, "weapon": "sniper",
                         "distance": 20, "headshot": True})
        players = snap()
        check(by_id(players, B)["hp"] == 0 and by_id(players, B)["alive"] is False,
              "sniper headshot: 75x2=150 one-shot kill (hp 0)")

        players = respawn(bob, "Bob")

        # --- shotgun far: 8 pellets at 40m = 8x2 = 16 -> hp 84 -----------------
        alice.send_json({"type": "weapon", "weapon": "shotgun"})
        snap()
        place([0, 0, 0], [40, 0, 0])
        time.sleep(0.5)
        alice.send_json({"type": "hit", "targetId": B, "weapon": "shotgun",
                         "pellets": [40] * 8})
        players = snap()
        check(by_id(players, B)["hp"] == 84 and by_id(players, B)["alive"],
              "shotgun far: 8 pellets @40m deal 16 -> hp 84, still alive")

        # --- melee: in-range 50 dmg, out-of-range rejected ----------------------
        place([0, 0, 0], [2, 0, 0])       # stored positions 2m apart (<=2.8 server range)
        alice.send_json({"type": "melee", "targetId": B})
        players = snap()
        check(by_id(players, B)["hp"] == 34, "melee in range: 50 damage -> hp 34 (from 84)")
        time.sleep(0.8)                   # melee cooldown 700ms (+place() delays)
        place([0, 0, 0], [10, 0, 0])      # 10m apart: server must reject
        alice.send_json({"type": "melee", "targetId": B})
        players = snap()
        check(by_id(players, B)["hp"] == 34, "melee out of range rejected: hp still 34")

        # --- tidy kill (hp34 -> 9 -> dead) so Bob respawns fresh ----------------
        alice.send_json({"type": "weapon", "weapon": "pistol"})
        snap()
        for expected in (9, 0):
            alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol", "distance": 10})
            players = snap()
            check(by_id(players, B)["hp"] == expected, f"pistol tidy hit: hp {expected}")
        check(by_id(players, B)["alive"] is False, "pistol finishes Bob -> dead")
        players = respawn(bob, "Bob")

        # --- one more Alice round win: streak 5 unlocks the launcher --------
        # (normal-mode unlock: launcher needs streak>=5; Alice has won the
        # pistol, shotgun, sniper and tidy-kill rounds above = streak 4.)
        place([0, 0, 0], [5, 0, 0])
        for expected in (75, 50, 25, 0):
            alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol", "distance": 5})
            players = snap()
            check(by_id(players, B)["hp"] == expected, f"pistol unlock-win hit: hp {expected}")
        check(by_id(players, B)["alive"] is False, "Alice wins again -> streak 5, launcher unlocked")
        players = respawn(bob, "Bob")

        # --- WALL / line-of-sight validation (server OCCLUDERS) -----------------
        # Coordinates from the warehouse in index.html, scaled x1.5 with the
        # maps: north wall at z~-31.5 (x -31.5..-24 segment), east wall at
        # x~-13.5 (z -31.5..-16.5).
        alice.send_json({"type": "weapon", "weapon": "pistol"})
        snap()
        # (i) pistol through the warehouse north wall: rejected, hp unchanged
        place([-27, 0, -34.5], [-27, 0, -28.5])   # outside -> inside, wall between
        alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol", "distance": 5})
        players = snap()
        check(by_id(players, B)["hp"] == 100, "pistol through wall rejected: hp still 100")
        # (i-b) same weapon, clear line of sight (both inside the warehouse): accepted
        place([-27, 0, -28.5], [-16.5, 0, -28.5])
        alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol", "distance": 7})
        players = snap()
        check(by_id(players, B)["hp"] == 75, "pistol with clear LOS accepted: hp 75")
        # (iii) melee through the warehouse east wall (2m apart) rejected
        place([-14.5, 0, -24], [-12.5, 0, -24])    # inside -> outside, east wall between
        time.sleep(0.8)
        alice.send_json({"type": "melee", "targetId": B})
        players = snap()
        check(by_id(players, B)["hp"] == 75, "melee through wall rejected (dist 2m <= 2.8): hp still 75")
        # (ii) explosion just outside the north wall: victim ~4m away but
        # sheltered behind the wall -> NO damage (owner placed far away)
        place([20, 0, 20], [-27, 0, -28.5])
        alice.send_json({"type": "explode", "pos": [-27, 1, -32.7], "owner": A,
                         "kind": "launcher", "projId": "boom-behind-wall"})
        players = snap()
        check(by_id(players, B)["hp"] == 75, "explosion behind wall: Bob undamaged (hp 75)")
        check(by_id(players, A)["hp"] == 100, "explosion behind wall: far owner undamaged")
        # (ii-b) same blast with clear line of sight at Bob's centre: 100 -> dead
        place([-20, 0, 0], [0, 0, 0])
        alice.send_json({"type": "explode", "pos": [0, 1, 0], "owner": A,
                         "kind": "launcher", "projId": "boom-clear-los"})
        players = snap()
        check(by_id(players, B)["hp"] == 0 and by_id(players, B)["alive"] is False,
              "explosion clear LOS: 100 damage kills Bob (hp75 -> 0)")
        players = respawn(bob, "Bob")
        # (iv) unlimited range: pistol claimed distance 120m is accepted now
        place([0, 0, 0], [5, 0, 0])
        alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol", "distance": 120})
        players = snap()
        check(by_id(players, B)["hp"] == 75, "pistol claimed distance 120m accepted (no range cap): hp 75")

        # --- launcher explosion: 100 at centre = one-tap kill ------------------
        place([-20, 0, 0], [0, 0, 0])
        alice.send_json({"type": "explode", "pos": [0, 1, 0], "owner": A,
                         "kind": "launcher", "projId": "boom-centre"})
        players = snap()
        check(by_id(players, B)["hp"] == 0 and by_id(players, B)["alive"] is False,
              "launcher centre: 100 damage -> Bob dead (hp 0)")
        check(by_id(players, A)["hp"] == 100, "launcher: far owner (>7.0m) undamaged")
        check(take_event(bob, "explode") is not None, "Bob receives explode event for effects")

        # Bob died to the centre blast: round reset revives him (Alice's
        # streak is now 6, so the launcher stays unlocked for falloff).
        players = respawn(bob, "Bob")
        check(by_id(players, B)["hp"] == 100 and by_id(players, A)["hp"] == 100,
              "both fresh at 100hp after centre-blast reset")

        # --- explosion mid-falloff: 3.25m into the 7.0m radius ----------------
        # Expected damage replicates the server formula exactly:
        # round(100 + (10-100) * (3.25/7.0)) = round(58.21...) = 58.
        place([-20, 0, 0], [0, 0, 0])
        alice.send_json({"type": "explode", "pos": [3.25, 1, 0], "owner": A,
                         "kind": "launcher", "projId": "boom-mid"})
        players = snap()
        mid_dmg = round(100 + (10 - 100) * (3.25 / 7.0))
        check(by_id(players, B)["hp"] == 100 - mid_dmg,
              f"launcher @3.25m (r=7.0): {mid_dmg} damage -> hp {100 - mid_dmg}")
        # reset Bob: sniper headshot (75x2=150) kills from hp42, then respawn
        alice.send_json({"type": "weapon", "weapon": "sniper"})
        snap()
        time.sleep(0.8)
        alice.send_json({"type": "hit", "targetId": B, "weapon": "sniper",
                         "distance": 20, "headshot": True})
        players = snap()
        check(by_id(players, B)["alive"] is False, "sniper headshot resets Bob for grenade test")
        players = respawn(bob, "Bob")
        place([-20, 0, 0], [0, 0, 0])

        # --- self-damage: owner at centre takes the full 100 (suicide) ----------
        alice.send_json({"type": "explode", "pos": [-20, 1, 0], "owner": A,
                         "kind": "launcher", "projId": "boom-self"})
        players = snap()
        check(by_id(players, A)["hp"] == 0 and by_id(players, A)["alive"] is False,
              "launcher self-damage: 100 damage = Alice suicide dead")
        check(by_id(players, B)["hp"] == 100, "launcher self-hit does not splash far Bob")
        players = respawn(alice, "Alice")
        check(by_id(players, A)["hp"] == 100 and by_id(players, B)["hp"] == 100,
              "both fresh at 100hp after self-blast reset")
        place([-20, 0, 0], [0, 0, 0])

        # --- thrown grenades: 3 accepted (count 3->0), 4th rejected -------------
        for i in range(3):
            gid = f"g{i + 1}"
            alice.send_json({"type": "projectile", "kind": "thrown", "id": gid,
                             "pos": [-19, 2, 0], "vel": [8, 3, 0], "owner": A})
            relayed = bob.wait_for(
                lambda m, gid=gid: m.get("type") == "projectile" and m.get("id") == gid,
                f"Bob receives thrown projectile {gid}")
            check(relayed.get("owner") == A, f"{gid} relayed with server-set owner")
            players = snap()
            check(by_id(players, A)["grenades"] == 2 - i,
                  f"after throw {i + 1}: Alice grenades = {2 - i} in snapshot")
        alice.send_json({"type": "projectile", "kind": "thrown", "id": "g4",
                         "pos": [-19, 2, 0], "vel": [8, 3, 0], "owner": A})
        bob.pump(0.6)
        leaked = [m for m in bob.inbox
                  if m.get("type") == "projectile" and m.get("id") == "g4"]
        check(not leaked, "4th grenade rejected: not relayed to Bob")
        players = snap()
        check(by_id(players, A)["grenades"] == 0, "grenade count stays 0 after rejected 4th")

        # thrown explosion: max 70 at centre (radius 6.0m)
        alice.send_json({"type": "explode", "pos": [0, 1, 0], "owner": A,
                         "kind": "thrown", "projId": "g1"})
        players = snap()
        check(by_id(players, B)["hp"] == 30, "thrown centre: 70 damage -> Bob hp 30")
        check(by_id(players, A)["hp"] == 100, "thrown: far Alice undamaged")

        # duplicate explosion report (same projId) is ignored
        alice.send_json({"type": "explode", "pos": [0, 1, 0], "owner": A,
                         "kind": "thrown", "projId": "g1"})
        players = snap()
        check(by_id(players, B)["hp"] == 30, "duplicate explode projId ignored (no double damage)")

        # --- respawn (round reset) resets grenades to 3 ------------------------
        # Alice's streak hit 0 when she died above, so the launcher is
        # locked again; she finishes herself with thrown centre blasts.
        alice.send_json({"type": "explode", "pos": [-20, 1, 0], "owner": A,
                         "kind": "thrown", "projId": "boom-suicide-1"})
        alice.send_json({"type": "explode", "pos": [-20, 1, 0], "owner": A,
                         "kind": "thrown", "projId": "boom-suicide-2"})
        players = snap()
        check(by_id(players, A)["alive"] is False, "Alice dead after two thrown self blasts")
        players = respawn(alice, "Alice")
        check(by_id(players, A)["grenades"] == 3, "respawn resets grenades to 3")
        check(by_id(players, A)["weapon"] == "pistol", "respawn resets weapon to pistol")

        # --- disconnect cleanup --------------------------------------------------
        bob.close(); clients.remove(bob)
        alice.pump(0.8)
        players = alice.latest_players(timeout=3)
        check(B not in players and A in players, "disconnect removes Bob, Alice remains")

        print("\nALL WEAPONS TESTS PASSED", flush=True)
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
        print("Weapons test server stopped.", flush=True)


if __name__ == "__main__":
    sys.exit(main())
