# TF2 Highlander (9v9) PUG Discord Bot

An Australian Team Fortress 2 Highlander PUG Discord bot built in Python (`discord.py` v2 + `aiohttp`) with automatic **`au.serveme.tf`** server booking, **Source RCON** server reuse & match-end detection, and Ozfortress/server role rules enforcement.

## Features

- **Always-On Self-Starting Queue (`0/18`):** Configure `PUG_CHANNEL_ID` (or run `/pug setup`) and players can add up anytime without an admin starting it.
- **CS:GO-Style Ready-Up (3m):** Pings all 18 players; drops unready players and reopens slots on timeout.
- **Mode Vote (30s):** Players vote **🔒 Restricted** vs **🔓 Unrestricted** right after Ready-Up (ties default to **Unrestricted**).
- **Captain Volunteer (1m) + Random Fallback:** Up to 2 volunteers, random fill if fewer than 2 volunteer.
- **`XYXYXY` Draft with Per-Pick Class Selection:**
  - Captains pick their classes first (in Restricted mode, captains cannot pick classes they are banned from).
  - After each draft pick, the drafted player chooses their class from their team's open Highlander classes before the other captain picks (45s timer with captain override on timeout).
  - **Tadpole Rules:** Tadpoles cannot pick **Demoman** or **Sniper** in *both* Restricted and Unrestricted PUGs (unless mod override is enabled).
  - **Restricted Class Bans (`⛔<class>`):** Drafted non-Tadpoles cannot pick classes they are banned from if a Tadpole is currently playing that class.
  - **Pick Priority:** In Restricted PUGs, all **Tadpoles** are picked first; in both modes, **previous-map Medics** are picked next (with Med Immunity persisted in `data/history.json`).
- **Map Vote (30s):** AU HL map pool (`cp_steel_f12`, `koth_ashville_final1`, `koth_cascade_rc1a`, `koth_product_final`, `koth_proot_b6c-alt2`, `pl_swiftwater_final1`, `pl_upward_f12`, `pl_vigil_rc10`).
- **`au.serveme.tf` Booking + RCON Reuse + Auto Match-End Detection:**
  - Auto-selects `ozfortress_hl_koth` (`koth_*`) or `ozfortress_hl_stopwatch` (`pl_*`/`cp_*`).
  - DMs the `connect` string to all 18 players (plus an ephemeral **Get Connect String** button in-channel).
  - Moves players in Lobby VC → BLU / RED VCs on live, and back to Lobby VC when the match ends.
  - Polls RCON `status` to automatically detect when players leave after the match, keeps the server alive for reuse via RCON (`exec` + `changelevel`) on the next PUG, and reopens the queue automatically.

## Setup

### 1. Create the Discord Bot
1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → **Bot**.
2. Copy the **Bot Token**.
3. Enable **Server Members Intent** under *Privileged Gateway Intents* (needed to read `Tadpole` and `⛔<class>` roles).
4. Under **OAuth2 → URL Generator**, select `bot` and `applications.commands`, and grant:
   - `Send Messages`, `Embed Links`, `Read Message History`, and `Move Members` (for VC auto-move).
5. Invite the bot to your server.

### 2. Get your `au.serveme.tf` API Key
1. Log into [https://au.serveme.tf](https://au.serveme.tf) with Steam.
2. Open your account settings and copy your AU region API key.

### 3. Install & Configure
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
Copy-Item .env.example .env
Copy-Item settings.example.toml settings.toml
```
- Put your secrets (`DISCORD_TOKEN`, `SERVEME_API_KEY`) in `.env`.
- Put all non-secret settings (channel IDs, role names, timers, map pool, `team_size`, `dev_mode`) in `settings.toml`.

> **Tip for testing:** Set `team_size = 2` and `dev_mode = true` in `settings.toml` to test the entire flow solo with `/pug sim_fill`.

### 4. Run the Bot
```powershell
python -m tf2_pug_bot.main
```

### 5. Run Tests
```powershell
pytest -v
```
