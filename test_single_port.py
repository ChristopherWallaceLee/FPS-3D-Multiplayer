#!/usr/bin/env python3
"""
Single-port (cloud mode) test for server.py using a raw-socket WS client.

Mimics Render/Railway: spawns `python server.py` with env PORT set
(LAN_FPS_* unset), so HTTP static files AND WebSocket upgrades must
both work on that ONE port, plus GET /health -> "ok".

  python test_single_port.py        # PORT defaults to 18003
  LAN_FPS_CLOUD_TEST_PORT=19003 python test_single_port.py

Every socket/url recv has a timeout (client sockets: 5s) so this test
can never hang. It kills only the server subprocess it spawned.
Exits non-zero on any failure. Stdlib only, like everything else here.
"""

import os
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_two_clients import RawWSClient, check, by_id, HOST, HERE  # noqa: E402

PORT = int(os.environ.get("LAN_FPS_CLOUD_TEST_PORT", "18003"))


def http_get(path, timeout=3):
    with urllib.request.urlopen(f"http://{HOST}:{PORT}{path}", timeout=timeout) as r:
        return r.status, r.read()


def main():
    env = dict(os.environ)
    env.pop("LAN_FPS_HTTP_PORT", None)     # must be pure cloud mode:
    env.pop("LAN_FPS_WS_PORT", None)       # PORT set, LAN_FPS_* unset
    env["PORT"] = str(PORT)
    server = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py")],
        cwd=HERE, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    clients = []
    try:
        # --- wait for the single port to answer HTTP -------------------------
        page = None
        deadline = time.time() + 15
        while time.time() < deadline:
            if server.poll() is not None:
                raise RuntimeError(f"server exited early:\n{server.stdout.read()}")
            try:
                status, body = http_get("/", timeout=3)
                check(status == 200, "single-port GET / returns 200")
                page = body.decode()
                break
            except OSError:
                time.sleep(0.25)
        check(page is not None, "single-port HTTP came up")
        check("<title>LAN FPS</title>" in page, "single-port page has LAN FPS title")

        status, body = http_get("/health")
        check(status == 200 and body == b"ok", 'GET /health -> 200 "ok"')
        status, body = http_get("/three.module.js", timeout=5)
        check(status == 200 and len(body) > 1_000_000,
              f"single-port serves three.module.js ({len(body)} bytes)")

        # A bare upgrade handshake on "/" works too (constructor asserts 101).
        carol = RawWSClient("Carol-root-upgrade", port=PORT, path="/")
        clients.append(carol)
        carol.close(); clients.remove(carol)

        # --- two players over wss-style path /ws on the SAME port ------------
        alice = RawWSClient("Alice", port=PORT, path="/ws"); clients.append(alice)
        bob = RawWSClient("Bob", port=PORT, path="/ws"); clients.append(bob)
        alice.send_json({"type": "join", "name": "Alice"})
        bob.send_json({"type": "join", "name": "Bob"})
        A = alice.wait_for(lambda m: m.get("type") == "welcome", "Alice welcome")["id"]
        B = bob.wait_for(lambda m: m.get("type") == "welcome", "Bob welcome")["id"]
        check(A != B, f"cloud mode: distinct ids ({A} vs {B})")

        alice.send_json({"type": "state", "pos": [0, 0, 0], "yaw": 0.0, "pitch": 0.0})
        bob.send_json({"type": "state", "pos": [5, 0, 0], "yaw": 1.0, "pitch": 0.0})
        alice.pump(0.4)
        players = alice.latest_players(timeout=5)
        check(set(players) == {A, B}, "cloud mode: snapshot has both players")
        check(by_id(players, B)["pos"] == [5.0, 0.0, 0.0], "cloud mode: Bob state relayed")

        alice.send_json({"type": "shoot", "weapon": "pistol",
                         "fromPos": [0, 1.7, 0], "dir": [0, 0, -1]})
        ev = bob.wait_for(lambda m: m.get("type") == "event" and m.get("event") == "shoot",
                          "Bob receives shoot event (cloud mode)")
        check(ev["id"] == A, "cloud mode: shoot event carries shooter id")

        alice.send_json({"type": "hit", "targetId": B, "weapon": "pistol", "distance": 5})
        players = alice.latest_players(timeout=5)
        check(by_id(players, B)["hp"] == 75, "cloud mode: pistol hit deals 25 (hp 75)")

        bob.close(); clients.remove(bob)
        alice.pump(0.6)
        players = alice.latest_players(timeout=5)
        check(B not in players and A in players, "cloud mode: disconnect cleanup works")

        print("\nALL SINGLE-PORT (CLOUD) TESTS PASSED", flush=True)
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
        print("Single-port test server stopped.", flush=True)


if __name__ == "__main__":
    sys.exit(main())
