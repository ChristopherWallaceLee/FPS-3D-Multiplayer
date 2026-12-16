# LAN FPS — Chromebook setup guide

> 🎒 **Playing at school on managed Chromebooks** (can't install or run
> anything)? You want the free cloud version instead — see
> **`SCHOOL_CLOUD.md`** (puts the game on Render; both Chromebooks
> just open the `https://…onrender.com` link). This file is the
> original home/LAN setup.

A tiny 3D multiplayer FPS for **two Chromebooks on the same Wi-Fi**.
One Chromebook (the HOST) runs the game server. The other (the GUEST)
only opens Chrome — nothing to install.

Everything uses the Python 3 standard library and one vendored copy of
Three.js that is already in this folder, so **no downloads are needed
while playing** (no pip, no npm, no internet).

## What you need

- 2 Chromebooks on the **same Wi-Fi router/network**
- A USB stick, Google Drive, or similar to copy the `lan-fps` folder
  to the HOST Chromebook
- ~5 minutes

## Step 1 — Copy the folder (HOST Chromebook only)

Copy the whole **`lan-fps`** folder to the HOST Chromebook (e.g. into
`My Files` / Downloads). The guest does **not** need the folder.

## Step 2 — Turn on Linux (HOST only, one time only)

1. Open **Settings → Advanced → Developers → Linux** and turn it on.
   (Chrome OS will install a small Linux environment.)
2. Open the **Terminal** app — look for "Terminal" in the app launcher
   (the Linux penguin / `>_ ` icon).
3. In Terminal, go into the folder, e.g.:

   ```bash
   cd ~/Downloads/lan-fps
   ```

   (Adjust the path if you copied it somewhere else.)

## Step 3 — Start the server (HOST)

In that same Terminal, run exactly this:

```bash
python3 server.py
```

You should see something like:

```
LAN FPS server is running!
  HOST  (this Chromebook):  http://127.0.0.1:8000
  GUEST (same Wi-Fi):       http://192.168.1.42:8000
```

**Write down the GUEST address (the `192.168.…` one)** — the guest
Chromebook needs it. Leave this Terminal window open while you play;
press `Ctrl+C` to stop the server when you're done.

> The game page uses port 8000 and the live game connection uses
> port 8765. If your school/work network blocks ports, see
> Troubleshooting below.

## Step 4 — Play!

- **HOST player:** in Chrome open `http://127.0.0.1:8000`
- **GUEST player:** in Chrome open `http://HOST-IP:8000`
  (replace `HOST-IP` with the `192.168.…` address printed above)

Note: on the guest, `localhost` / `127.0.0.1` would point at the
*guest's own* Chromebook — that's why you must use the host's IP.

Both players: type a name → **PLAY** → click the game once so it
grabs the mouse. That's it — you're both in the same arena.

## Controls

| Key / mouse | Action |
|---|---|
| Mouse | Look around |
| `W` `A` `S` `D` | Move |
| `Ctrl` (hold) | **Sprint** — faster movement |
| `C` | **Crouch** |
| `C` while sprinting | **Slide** |
| `Shift` (hold) | **ADS** — aim down sights (zoom; slows you down; sniper gets a scope) |
| `Space` | Jump (clears 1 m crates/low walls) |
| `1` `2` `3` `4` `5` `6` `7` `8` or mouse wheel | Switch weapon: pistol / shotgun / sniper / grenade launcher / marksman / assault rifle / LMG / Ballistic Knife |
| Click / hold mouse | Fire |
| `R` | Reload current weapon (switching weapon cancels the reload) |
| `Q` | Throw grenade (3 per life, bounces, 2 s fuse) |
| `E` | Melee swing (50 damage, 500 ms cooldown = 2 hits/sec, needs to be right up close) |
| `Tab` (hold) | Scoreboard |
| `Esc` | Release the mouse |

Reserve ammo is infinite; only magazine size matters, and each weapon remembers its own partially-used mag when you switch away and back.

## Weapons (the server decides every damage number)

Clients only report *"my weapon hit player X at distance Y"* — the
server looks the damage up itself, so a modified client claiming
999 damage does nothing. The server also checks line-of-sight
against the map (shots, explosions and melee through walls/floors
are rejected) and maximum ranges (pistol 80 m, shotgun pellets
60 m, sniper 250 m). Normal deaths spectate — no automatic 3 s respawn
(that applies only to Gun Game).

| # | Weapon | Mag | Damage (server) | Fire interval | Reload | Notes |
|---|---|---|---|---|---|---|
| 1 | Pistol | 6 | **25** / hit | 250 ms (hold = auto) | 900 ms | 4 hits kill. Max range 80 m. ADS FOV 55 |
| 2 | Shotgun | 4 | **13 / 8 / 4 / 2 per pellet** at ≤4 m / ≤10 m / ≤20 m / >20 m (8 pellets, max 104 up close) | 900 ms | 2400 ms | Wide hip spread, tighter ADS. Pellets beyond 60 m dropped. ADS FOV 58 |
| 3 | Sniper | 2 | **100** / hit | 1400 ms | 2200 ms | **One-shot kill.** Accurate **only** while ADS (scope overlay, FOV 18); hip fire is very inaccurate. Max range 250 m |
| 4 | Grenade launcher | 1 | Explosion **75 → 10** over 6.5 m radius | — | 1800 ms | Lobbed shell (speed 30, slight gravity), explodes on impact **or on hitting a player**. **Self-damage applies!** ADS FOV 48 |
| — | Thrown grenade (`Q`) | 3 per life | Explosion **70 → 10** over 6.0 m radius | — | — | Bounces with damping, 2 s fuse. No pickups — when they're gone, they're gone until respawn |
| — | Melee (`E`) | — | **50** | 500 ms cooldown (2 hits/sec) | — | Server checks you're within 2.8 m of the target and no wall is between you |

### Normal mode (keys 1–8)

| # | Weapon | Mag | Damage | Notes |
|---|---|---|---|---|
| 1 | Pistol | 6 | 25 / hit | 4 hits kill. Max range 80 m. |
| 2 | Shotgun | 4 | 13 / 8 / 4 / 2 pellets at ≤4 m / ≤10 m / ≤20 m / >20 m | 8 pellets, max 104 up close. |
| 3 | Sniper | 2 | 100 / hit | One-shot kill; accurate only while ADS. |
| 4 | Grenade launcher | 1 | Blast 75 → 10 over 6.5 m radius | Self-damage applies. |
| 5 | SMG | 30 | 18 / hit | Auto, fast fire. |
| 6 | Assault rifle | 25 | 28 / hit | Auto. |
| 7 | Marksman | 24 | 34 / hit | Precise. |
| 8 | LMG | 60 | 22 / hit | Move slower. |

### Gun Game ladder

Pistol → SMG → Shotgun → Assault Rifle → Marksman → Sniper → Grenade Launcher → Crossbow → **Ballistic Knife** (first to finish wins).

### Sticks & Stones

| # | Weapon | Damage | Points |
|---|---|---|---|
| 1 | Ballistic Knife | 60 (knife kill = 2 pts) | Knife kill = 2 pts |
| 2 | Crossbow | 85 | 1 pt per kill |
| 3 | Tomahawk | 60 | 1 pt per kill; resets victim's points to 0 |

### Heals

Green medkits (+50 HP) on each map. Walk over/pickup; pack returns after 20 s. Only available if hurt.

### Maps

Choose map in menu:

- **Depot** — warehouse + house (same layout as home-LAN maps)
- **Canyon** — plateaus, watchtower, rocks; sandy terrain
- **Town** — buildings, street, market

### Movement

- **Ctrl** (hold) — sprint
- **C** — crouch
- **C** while sprinting — slide
- **Shift** — ADS (aim down sights)
- **Space** — jump

### Spectating

In Normal and Sticks modes: after death you spectate the remaining alive player until the round ends.

### Modes

Choose mode in menu before PLAY; changeable later from death overlay buttons:

- **Normal** — elimination: die and you spectate until ONE player is alive, who wins the round. Auto new round ~3 s.
- **Gun Game** — CoD style: start with Pistol, each kill moves you to the next gun in the ladder. Dying drops you one gun back. First player to finish with the final **Ballistic Knife** wins. Respawn as normal.
- **Sticks & Stones** — only Ballistic Knife/Crossbow/Tomahawk are available. Knife kill = 2 pts, crossbow = 1 pt, tomahawk = 1 pt (and resets victim's points to 0). Elimination like Normal — last alive wins.

### Scoreboard

Top-right scoreboard shows: kills (K) / deaths (W) / current win-streak (🔥) / level (Lv). A round banner appears when someone wins a round.

- **Normal/Sticks:** winning player gets a round banner; scoreboard updates.
- **Gun Game:** scoreboard tracks progress toward the Ballistic Knife finish.

- **Warehouse (north-west):** walls with doorway gaps, interior pillars,
  crates and a partition — plus a staircase (walk-up 0.5 m steps) to a
  roof platform with a low parapet.
- **2-level house (south-east):** partitioned ground floor with a doorway,
  an upper balcony floor, and a staircase along the east wall to reach it.
- **Everywhere else:** 1 m crates and low walls you can jump onto, and a
  raised centre platform. Player physics uses a generalized
  "support height" (step-up tolerance 0.55 m), so stairs are walkable,
  crates are jumpable, and players on roofs/stairs replicate correctly
  to the other Chromebook. Spawn points are in open ground at the edges.
  Players also collide with each other (you can't walk through people),
  and launcher shells detonate on hitting a player.

## Troubleshooting

**Guest page won't load / "site can't be reached"**
- Are both Chromebooks on the **exact same Wi-Fi network** (same
  router name)? Guest/school networks often isolate devices.
- Did you use the host's `192.168.…` address, not `localhost`?
- Is the server still running in the Terminal (don't close it)?
- Try the host's address from the guest in a browser tab only —
  if the game page loads but PLAY fails, see below.

**Page loads but PLAY says "Could not connect"**
- The game connection uses port `8765` in addition to `8000`.
  Some networks block extra ports — try a home/home-router network
  rather than a school/corporate/guest network if possible.
- Check both devices are not on a "Guest Wi-Fi" SSID: guest SSIDs
  usually enable **client isolation**, which stops devices from
  seeing each other at all. Use the main SSID.

**`python3: command not found`**
- Linux isn't enabled yet (Step 2), or you're in the wrong terminal.
  Use the Chrome OS **Terminal** app, not a website. After enabling
  Linux you may need to open Terminal once and let it finish setup.

**Mouse won't look around / pointer lock feels stuck**
- Click the game once after pressing PLAY — Chrome only grabs the
  mouse after a real click. `Esc` releases it; click again to re-grab.
- If pointer lock is blocked (some managed Chromebooks restrict it),
  the game falls back to **hold-and-drag** mouse look automatically.
- Make sure the browser window has focus.

**Someone's name/game is frozen**
- Reload the page (`Ctrl+R`) and press PLAY again.
- Check the host Terminal: it logs joins/leaves. If the server
  crashed, restart it with `python3 server.py`.

**"Address already in use" when starting the server**
- Another copy of the server is already running (maybe in another
  Terminal tab). Close it (`Ctrl+C`) or open a new tab and `cd`
  into the folder again. Ports `8000`/`8765` can only be used once.

## Known limitations (it's a prototype!)

- Positions are trusted from the clients — a determined cheater with a
  modified page could teleport. Fine for friends on a couch; do not
  put this on the public internet.
- No anti-lag / hit validation beyond "shooter and victim alive",
  basic per-weapon rate limiting, server-side melee range (3 m) and
  AoE distance checks: the shooter still raycasts locally and the
  server trusts *who* it hit (but never the claimed damage number).
- Two players is the happy path; a few more browsers will also work,
  but netcode is the simplest possible relay (~20 position updates/sec).
- No mobile/touch controls — mouse + keyboard only.
- The server folder is served as static files over plain HTTP on your
  LAN. Don't expose ports 8000/8765 beyond your own Wi-Fi.

## Progress saving

Progress (wins, kills, deaths, win-streak current/best, level/XP) is saved
on the server keyed by the player name exactly as typed (case-insensitive-ish).
- **Same name later restores your stats** — shown in the scoreboard (top-right) and
  welcome-back line when you rejoin.
- **Sharing a name shares stats** — anyone who types the same name shares the same
  progress (no password protection).
- **Home LAN**: progress.json lives on the server and persists across restarts.
- **Render free tier**: the filesystem is ephemeral, so progress can reset when the
  server restarts or redeploys. Keep the same name to keep your stats as long as the
  server persists; accept that redeploy resets progress.

## Files in this folder

| File | What it is |
|---|---|
| `server.py` | The whole server (Python stdlib only): serves the game on port 8000 and runs the WebSocket game relay on port 8765 |
| `index.html` | The entire game client — open it only via the server URLs above |
| `three.module.js` | Vendored Three.js (0.160.0) so no internet/CDN is needed in the room |
| `README_CHROMEBOOK.md` | This file |
| `test_two_clients.py` | Optional self-test (starts the server, connects 2 fake players, checks join/state/pistol damage/death/respawn) — not needed to play |
| `test_weapons.py` | Optional weapons self-test (shotgun falloff, sniper damage, explosions + self-damage, grenade limit, melee range, weapon snapshots) — not needed to play. Both tests honour `LAN_FPS_HTTP_PORT` / `LAN_FPS_WS_PORT` env vars if 8000/8765 are taken |
