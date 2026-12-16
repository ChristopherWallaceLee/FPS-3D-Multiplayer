# Play LAN FPS at school on managed Chromebooks (free cloud hosting)

**The idea:** instead of running the server on a laptop at school,
you put the game on a free cloud website (**Render**) once, at home.
At school, both managed Chromebooks just open the same
`https://….onrender.com` link in Chrome — **nothing to install,
nothing to run**, and it all goes out over normal HTTPS (port 443),
which is what school Wi-Fi/proxies are built for.

You do this once from a normal PC (e.g. your Windows PC at home) with
a web browser. No coding needed.

> **Before you start:** check your school's rules about games/devices
> during school time, and only play when you're allowed to. Also:
> **anyone who has the link can join the game** (there are no accounts
> or passwords) — only share the link with your friend.

---

## Part 1 — Put the game files on GitHub (once, ~5 minutes)

Render deploys websites from a **GitHub repository**, so this step is
required. (There is no "upload a zip and go" path for Render web
services.)

1. Go to <https://github.com> and create a free account (or sign in).
2. Click **+ → New repository**.
   - Name it e.g. `lan-fps-school`
   - Choose **Public** (simplest; your game code will be visible to
     anyone who finds the repo — that's fine, there are no secrets in it)
   - Leave "Add a README" unchecked. Click **Create repository**.
3. On the new repo page click **Add file → Upload files**.
4. Open the `lan-fps` folder on your PC, select **all its contents**
   (files, not the folder itself): `server.py`, `index.html`,
   `three.module.js`, `Procfile`, `requirements.txt`, `runtime.txt`,
   `render.yaml`, the guides and tests — then drag them onto the
   GitHub upload box. (`three.module.js` is ~1.2 MB; that's fine.)
5. Click **Commit changes**.

> ⚠️ The files must end up in the **root of the repo** (you should see
> `server.py` listed on the repo's main page). Don't upload the
> `lan-fps` *folder itself*, or everything ends up nested one level
> deep — if that happens, just delete and re-upload the contents.

## Part 2 — Deploy it on Render for free (once, ~5 minutes)

1. Go to <https://render.com> and sign up (choose **"Sign in with
   GitHub"** — easiest, it can then see your repo).
2. Click **New + → Web Service**.
3. Choose **Build and deploy from a Git repository**, connect your
   `lan-fps-school` repo.
4. Fill in the settings exactly like this:

   | Setting | Value |
   |---|---|
   | Name | `lan-fps` (any name; becomes part of your URL) |
   | Region | leave the default |
   | Branch | `main` |
   | **Runtime** | **Python** |
   | **Build Command** | `pip install -r requirements.txt` |
   | **Start Command** | `python server.py` |
   | **Plan** | **Free** |

   Leave **Root Directory blank** (your files are in the repo root —
   see Part 1). The `runtime.txt` file in the repo pins Python 3.12;
   if Render asks about a Python version, 3.12.x is correct (the
   `PYTHON_VERSION` setting overrides `runtime.txt` if ever needed).

   **About the port — important:** you do *not* type a port anywhere.
   Render automatically gives your service a `PORT` environment
   variable, and `server.py` detects it and switches to single-port
   cloud mode (game page **and** live game connection on one port).
   Setting your own port would break this.
5. Click **Create Web Service**. After a minute or two Render shows
   your URL, e.g. `https://lan-fps-xxxx.onrender.com`.
   In Render's **Logs** tab you should see:
   `LAN FPS CLOUD mode (single port) - starting...`

   (Shortcut alternative: the included `render.yaml` is a Render
   "Blueprint" describing these same settings — **New + → Blueprint**
   in Render. The manual steps above are fine too; pick one.)

6. Open your URL at home once to check: you should see the game menu.
   Under the PLAY button the status line should say
   **"Cloud mode (wss same-origin)"**.

## Part 3 — Play at school

1. Send your friend the **exact same `https://…onrender.com` link**
   (no `localhost`, no IP numbers — just that link).
2. On both school Chromebooks: open the link in Chrome → type your
   name → **PLAY** → click the game once to grab the mouse.
3. That's it. Because links, game updates and the live connection are
   all normal encrypted web traffic (HTTPS/WSS on port 443), managed
   Chromebooks and school proxies normally let it straight through —
   no installs, no special ports.

**Mode and map choices** are made in the game menu before PLAY —
   select a mode (Normal/Gun Game/Sticks & Stones) and a map
   (Depot/Canyon/Town) before starting.

**Progress saving:** wins, kills, deaths, win-streak and level/XP are
   saved on the server keyed by your player name. On home LAN this
   persists indefinitely. On Render's free tier the filesystem is
   ephemeral — progress can reset when the server restarts or redeploys.
   (Accepted: you can always re‑type your name to continue from where
   you left off, or keep the same name if the server is still running.)
   Keep the same name to keep your stats; anyone sharing your name
   shares the same stats (no password).

**Free-tier wake-up:** free Render services sleep after ~15 minutes
   without visitors. The *first* load after idle can take **30–60
   seconds** (blank/slow page, or the service "spinning up"). Just wait
   a minute and refresh — then it stays awake while you play. Tell your
   friend to open the link early so it wakes up before break ends!

## Troubleshooting

| Symptom | Try this |
|---|---|
| Page blank / very slow to load | It's probably waking up. Wait 60 s, then hard-refresh (`Ctrl+Shift+R`). |
| Menu loads, PLAY says "connecting…" forever | Check the status line under PLAY says **Cloud mode (wss same-origin)**. Hard-refresh. If it says "Local LAN mode" you've opened the wrong address — use the `https://…onrender.com` link. |
| One Chromebook works, the other doesn't | Re-type/paste the exact same link on both. Try the other browser profile. Ask yourself if that device is on a different (e.g. guest) network. |
| Nothing loads at all at school but it works at home | The school may block some sites/categories. That's a school policy/filter decision — don't try to get around it; play at home via the local mode instead (see below). |
| Still stuck? Check the server side | Open your Render dashboard → your service → **Logs**. You should see the "CLOUD mode" banner and `[join]` lines when you press PLAY. No join lines + a "connecting…" client = the browser never reached the server (network/filter), not a game bug. |
| `?ws=` override | Debugging last resort only: appending `?ws=wss://YOUR-SITE.onrender.com/ws` forces where the live connection goes. Normal players should never need it. (`?local=1` forces the home-LAN mode and will *not* work on Render.) |

## Updating the game later

Edit files on your PC as usual, then on GitHub open the repo →
click the changed file → pencil icon (or **Add file → Upload files**
with the new version) → commit to `main`. Render redeploys
automatically within a minute or two. **Players must fully reload
the page** (close/reopen the tab) to get the new version.

## Other free hosts (brief)

The same trick works anywhere that (a) runs `python server.py` from
the `Procfile` and (b) injects a `PORT` variable — e.g. Railway or
Heroku-style hosts. `server.py` already handles that case; nothing
extra to configure except pointing the host at this folder/repo.

## Playing at home (unchanged)

Nothing about the original setup changed: with no `PORT` set,
`python3 server.py` still runs the two-port local mode (page on
8000, game connection on 8765) from `README_CHROMEBOOK.md`.
