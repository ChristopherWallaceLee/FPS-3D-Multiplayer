#!/usr/bin/env python3
"""
Two-client test for server.py using a raw-socket WebSocket client.

This test needs no third-party libraries either (mirrors the server):
  python test_two_clients.py

It starts server.py as a subprocess, checks the HTTP page, then speaks
raw WebSocket frames: two players join, move, one shoots the other
with the pistol (25 damage/hit, 4 hits = death), the dead player tries
to shoot back (should be ignored), then respawns.
See test_weapons.py for the full weapon/explosion/melee suite.
Exits non-zero on any failure.
"""

import base64
import hashlib
import json
import os
import select
import socket
import struct
import subprocess
import sys
import time
import urllib.request

HOST = "127.0.0.1"
# Defaults match server.py; override with LAN_FPS_HTTP_PORT / LAN_FPS_WS_PORT
# if port 8000/8765 is already taken on the test machine.
HTTP_PORT = int(os.environ.get("LAN_FPS_HTTP_PORT", "8000"))
WS_PORT = int(os.environ.get("LAN_FPS_WS_PORT", "8765"))
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
HERE = os.path.dirname(os.path.abspath(__file__))


def check(cond, label):
    print(("PASS: " if cond else "FAIL: ") + label, flush=True)
    if not cond:
        raise AssertionError(label)


class RawWSClient:
    """Minimal WebSocket client: handshake + masked sends + frame reads."""

    def __init__(self, name, port=None, path="/"):
        # port/path default to the two-port local mode; the single-port
        # cloud test passes its $PORT and path="/ws" instead.
        self.name = name
        self.buf = bytearray()
        self.inbox = []          # parsed JSON messages waiting to be consumed
        port = WS_PORT if port is None else port
        self.sock = socket.create_connection((HOST, port), timeout=5)
        self.sock.settimeout(5)  # every recv below can time out - never hang
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {HOST}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("server closed during handshake")
            resp += chunk
        head, _, rest = resp.partition(b"\r\n\r\n")
        self.buf += rest
        check(b"101" in head.split(b"\r\n")[0], f"{name}: handshake 101")
        expected = base64.b64encode(
            hashlib.sha1((key + GUID).encode()).digest()).decode()
        check(expected.encode() in head, f"{name}: Sec-WebSocket-Accept correct")

    def send_text(self, text):
        payload = text.encode()
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        header = bytes([0x81])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(header + mask + masked)

    def send_json(self, obj):
        self.send_text(json.dumps(obj))

    def _parse_frames(self):
        while len(self.buf) >= 2:
            b1, b2 = self.buf[0], self.buf[1]
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            offset = 2
            if length == 126:
                if len(self.buf) < 4:
                    return
                length = struct.unpack(">H", self.buf[2:4])[0]
                offset = 4
            elif length == 127:
                if len(self.buf) < 10:
                    return
                length = struct.unpack(">Q", self.buf[2:10])[0]
                offset = 10
            mask_key = None
            if masked:
                if len(self.buf) < offset + 4:
                    return
                mask_key = self.buf[offset:offset + 4]
                offset += 4
            if len(self.buf) < offset + length:
                return
            payload = bytearray(self.buf[offset:offset + length])
            del self.buf[:offset + length]
            if mask_key:
                for i in range(length):
                    payload[i] ^= mask_key[i % 4]
            if opcode == 1:
                self.inbox.append(json.loads(payload.decode()))

    def pump(self, seconds):
        """Readsocket for up to `seconds`, queueing any JSON messages."""
        deadline = time.time() + seconds
        while time.time() < deadline:
            timeout = max(0.0, deadline - time.time())
            r, _, _ = select.select([self.sock], [], [], min(timeout, 0.2))
            if r:
                chunk = self.sock.recv(65536)
                if not chunk:
                    return
                self.buf += chunk
                self._parse_frames()

    def wait_for(self, predicate, label, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for i, m in enumerate(self.inbox):
                if predicate(m):
                    return self.inbox.pop(i)
            self.pump(0.2)
        raise AssertionError(f"{self.name}: timed out waiting for {label}; inbox={self.inbox}")

    def latest_players(self, timeout=5.0):
        msg = self.wait_for(lambda m: m.get("type") == "players", "players snapshot", timeout)
        # Drain briefly for a fresher snapshot, keep the last one.
        self.pump(0.3)
        latest = msg
        rest = []
        for m in self.inbox:
            if m.get("type") == "players":
                latest = m
            else:
                rest.append(m)
        self.inbox = rest
        return {p["id"]: p for p in latest["players"]}

    def close(self):
        try:
            mask = os.urandom(4)
            self.sock.sendall(bytes([0x88, 0x80]) + mask)
        except OSError:
            pass
        self.sock.close()


def by_id(players, pid):
    return players[pid]


def main():
    # --- start the real server as a subprocess -----------------------------
    server = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py")],
        cwd=HERE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    clients = []
    try:
        # Wait for HTTP to answer.
        page = None
        for _ in range(50):
            if server.poll() is not None:
                out = server.stdout.read() if server.stdout else ""
                raise RuntimeError(f"server exited early:\n{out}")
            try:
                with urllib.request.urlopen(f"http://{HOST}:{HTTP_PORT}/", timeout=2) as r:
                    check(r.status == 200, "HTTP GET / returns 200")
                    page = r.read().decode()
                break
            except OSError:
                time.sleep(0.2)
        if page is None:
            raise AssertionError("HTTP server never came up")
        check("<title>LAN FPS</title>" in page, "HTTP page has <title>LAN FPS</title>")
        check("three.module.js" in page, "page references vendored three.module.js")

        # --- two players join ------------------------------------------------
        alice = RawWSClient("Alice"); clients.append(alice)
        bob = RawWSClient("Bob"); clients.append(bob)
        alice.send_json({"type": "join", "name": "Alice"})
        bob.send_json({"type": "join", "name": "Bob"})
        wa = alice.wait_for(lambda m: m.get("type") == "welcome", "Alice welcome")
        wb = bob.wait_for(lambda m: m.get("type") == "welcome", "Bob welcome")
        check(wa["id"] != wb["id"], f"distinct ids assigned ({wa['id']} vs {wb['id']})")

        # --- both report state; snapshots must show both ---------------------
        alice.send_json({"type": "state", "pos": [1, 0, 2], "yaw": 0.5, "pitch": 0.1})
        bob.send_json({"type": "state", "pos": [-3, 0, 4], "yaw": -1.0, "pitch": 0.0})
        players = alice.latest_players()
        check(set(players) == {wa["id"], wb["id"]}, "snapshot contains both players")
        check(by_id(players, wa["id"])["pos"] == [1.0, 0.0, 2.0], "Alice state relayed")
        check(by_id(players, wb["id"])["yaw"] == -1.0, "Bob state relayed")
        check(by_id(players, wb["id"])["hp"] == 100, "Bob starts at 100 HP")
        check(by_id(players, wb["id"]).get("weapon") == "pistol", "Bob starts with pistol in snapshot")
        check(by_id(players, wb["id"]).get("grenades") == 3, "Bob starts with 3 grenades in snapshot")

        # --- Alice shoots; Bob should see the shoot event --------------------
        alice.send_json({"type": "shoot", "weapon": "pistol",
                         "fromPos": [0, 1.7, 0], "dir": [0, 0, -1]})
        ev = bob.wait_for(lambda m: m.get("type") == "event" and m.get("event") == "shoot",
                          "Bob receives Alice shoot event")
        check(ev["id"] == wa["id"], "shoot event carries shooter id")

        # --- 4 pistol hits x 25 damage kill Bob ------------------------------
        death = None
        for i, expected_hp in enumerate([75, 50, 25, 0]):
            alice.send_json({"type": "hit", "targetId": wb["id"],
                             "weapon": "pistol", "distance": 10})
            alice.pump(0.4); bob.pump(0.2)
            players = alice.latest_players(timeout=3)
            check(by_id(players, wb["id"])["hp"] == expected_hp,
                  f"after pistol hit {i+1}: Bob HP = {expected_hp} (server damage=25)")
            # collect death/hit events from both inboxes
            for c in (alice, bob):
                for m in list(c.inbox):
                    if m.get("type") == "event" and m.get("event") == "death":
                        death = m; c.inbox.remove(m)
        check(death is not None, "death event broadcast after 4th pistol hit")
        check(death["victim"] == wb["id"] and death["killer"] == wa["id"],
              "death event names victim and killer")
        players = alice.latest_players()
        check(by_id(players, wb["id"])["alive"] is False, "Bob alive=false after death")
        check(by_id(players, wb["id"])["deaths"] >= 1, "Bob deaths>=1 (saved profile may add more)")
        check(by_id(players, wa["id"])["kills"] >= 1, "Alice kills>=1")

        # --- dead Bob cannot damage Alice ------------------------------------
        bob.send_json({"type": "hit", "targetId": wa["id"], "weapon": "pistol", "distance": 5})
        bob.pump(0.3)
        players = alice.latest_players()
        check(by_id(players, wa["id"])["hp"] == 100, "dead player's hit is rejected by server")

        # --- Normal elimination: respawn ignored, round auto-resets ---------
        # NOTE: the 3s auto-reset timer started at Bob's death and the pumps
        # above already consumed part of it, so by the time we check he may
        # legitimately be back. Prove elimination via the roundEnd event
        # (winner = Alice, the last player alive) instead of a timing race.
        bob.send_json({"type": "respawn"})
        bob.pump(0.5); alice.pump(0.3)
        round_ends = [m for c in (alice, bob) for m in c.inbox
                      if m.get("type") == "event" and m.get("event") == "roundEnd"]
        check(any(m.get("winnerId") == wa["id"] for m in round_ends),
              "normal elimination: roundEnd broadcast, Alice wins as last alive")
        players = alice.latest_players(timeout=3)
        # Alice is the last alive player -> roundEnd, then server resets
        # everyone after ~3s. Poll for Bob back alive at full HP.
        deadline = time.time() + 12
        while time.time() < deadline:
            alice.pump(0.3)
            players = alice.latest_players(timeout=3)
            if by_id(players, wb["id"])["alive"] and by_id(players, wb["id"])["hp"] == 100:
                break
        check(by_id(players, wb["id"])["alive"] is True, "Bob alive again after round reset")
        check(by_id(players, wb["id"])["hp"] == 100, "Bob HP reset to 100 after round reset")
        check(by_id(players, wb["id"])["kills"] == 0 and by_id(players, wb["id"])["deaths"] >= 1,
              "Bob keeps kill/death score after round reset")

        # --- damage works again in the new round ------------------------------
        alice.send_json({"type": "hit", "targetId": wb["id"],
                         "weapon": "pistol", "distance": 5})
        players = alice.latest_players(timeout=3)
        check(by_id(players, wb["id"])["hp"] == 75, "post-reset pistol hit deals 25 again")

        # --- disconnect cleanup ----------------------------------------------
        bob.close(); clients.remove(bob)
        alice.pump(0.8)
        players = alice.latest_players(timeout=3)
        check(wb["id"] not in players and wa["id"] in players,
              "disconnect removes Bob from snapshots, Alice remains")

        print("\nALL TESTS PASSED", flush=True)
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
        print("Test server stopped.", flush=True)


if __name__ == "__main__":
    sys.exit(main())
