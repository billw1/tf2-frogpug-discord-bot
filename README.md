# TF2 Highlander (9v9) PUG Discord Bot

An Australian Team Fortress 2 Highlander (9v9) PUG Discord bot built in Python (`discord.py` v2 + `aiohttp`) with automatic **`au.serveme.tf`** server booking, **Source RCON** server reuse, **`logs.tf`** match-end detection, voice channel & Discord Scheduled Event automation, and Ozfortress/server role rules enforcement.

## PUG Lifecycle Flow

```mermaid
flowchart TD
    Start(["Bot Ready or /pug setup"]) --> Queue

    subgraph Q["1. Queue (0/18)"]
        Queue["Players Join / Leave<br/>Live role sync, Lobby VC status & Scheduled Event at 6+"]
        IdleCheck{"Idle or Offline ≥ 90m?<br/>(Immune if Online, in Lobby VC, or in TF2)"}
        Nudge["Shared 'Still here' Nudge (10m grace)"]
        Expire["Remove Expired Player"]
        Queue --> IdleCheck
        IdleCheck -- "Yes" --> Nudge
        Nudge -- "Clicks 'Still here' or active" --> Queue
        Nudge -- "Grace expires" --> Expire --> Queue
    end

    Queue -- "18/18 Players" --> ReadyUp

    subgraph R["2. Ready-Up, Mode & Map Vote"]
        ReadyUp["Ready-Up (2m)<br/>Pings unready players; 5m auto-ready from Join/Ready"]
        ReadyCheck{"All 18 Ready?"}
        DropUnready["Drop Unready / Declined Player(s)"]
        ModeVote["Mode Selection<br/>Auto by Tadpoles (1–4 → Restricted; 0 or 5+ → Unrestricted)<br/>or optional 30s Mode Vote (mode_vote = true)"]
        MapVote["Map Vote (30s)<br/>Weighted draw with soft recency decay (0.5x → 0.75x → 1.0x)<br/>(Ends early only when all players vote)"]
        CapVol["Captain Volunteer (60s)<br/>Non-Tadpoles volunteer; random fill if under 2<br/>(Lower tier gets BLU 1st pick)"]
        CapClass["Captain Class Pick (120s)<br/>Both captains pick any open class<br/>(Random auto-pick on timeout)"]

        ReadyUp --> ReadyCheck
        ReadyCheck -- "Not Ready or Timeout" --> DropUnready --> Queue
        ReadyCheck -- "18/18 Ready" --> ModeVote --> MapVote --> CapVol --> CapClass
    end

    CapClass --> DraftLoop

    subgraph D["3. Draft (Snake / Alternating)"]
        DraftLoop["Captain Drafts Player (120s)<br/>Priority: Tadpoles (Restricted) → Prev Medics → Pool<br/>(Odd-Tadpole snake reset in Restricted)"]
        ClassPick["Drafted Player Picks Class (90s)<br/>Tadpoles: no Demo/Sniper<br/>Restricted: class bans active if Tadpole on class<br/>(Opposite captain can draft in parallel)"]
        CapOverride["Captain Class Override (90s)<br/>Auto-picks legal class if both time out"]
        AutoClass["Auto-Assign Last Open Class"]
        DraftDone{"All Players &<br/>Classes Assigned?"}

        DraftLoop -- "1 class left on team" --> AutoClass --> DraftDone
        DraftLoop -- "2+ classes left" --> ClassPick
        ClassPick -- "90s Timeout" --> CapOverride --> DraftDone
        ClassPick -- "Picked" --> DraftDone
        DraftDone -- "No (auto-places final player)" --> DraftLoop
    end

    DraftDone -- "Yes" --> ReuseCheck

    subgraph M["4. Server Launch"]
        ReuseCheck{"reuse_server = true &<br/>Active Reservation?"}
        RconReuse["Reuse Server via RCON<br/>exec config + changelevel"]
        BookFresh["Book Fresh Server<br/>via au.serveme.tf API"]
        GoLive["Go Live<br/>Move Lobby VC → BLU / RED VCs<br/>Show Connect Button, Draw Result Banner, STV/SDR & Optional DMs"]

        ReuseCheck -- "Yes" --> RconReuse
        RconReuse -- "RCON Fails" --> BookFresh
        ReuseCheck -- "No" --> BookFresh
        RconReuse -- "OK" --> GoLive
        BookFresh --> GoLive
    end

    GoLive --> Monitor

    subgraph L["5. Live Match & Cleanup"]
        Monitor["Live Match Monitor<br/>RCON sets logstf_title & tournament config<br/>Polls SDR info, logs.tf, serveme.tf & RCON status"]
        EndTrigger{"Match End Triggered?"}
        Finish["Finish PUG<br/>Save Medics & Played Map to data/history.json<br/>Return BLU/RED VC → Lobby VC<br/>Archive Finished Embed + logs.tf URL<br/>Release server if reuse_server = false or End Server"]

        Monitor --> EndTrigger
        EndTrigger -- "logs.tf match log uploaded<br/>Reservation expired<br/>Server empty after grace<br/>Host clicks End PUG / End Server" --> Finish
    end

    Finish -- "Auto-reopen Fresh Queue" --> Queue
```

## Features

- **PUG Interest Planner & `#pug-announcements` Flow (`/pug plan`, `/pug fills`):** Hosts open a compact ephemeral setup wizard pre-filled from `[planner]` in `settings.toml` (`6pm`–`10pm` AEDT/AEST defaults, `@Pugger` ping toggle, and edit modal) posting into `announcements_channel_id` (`#pug-announcements`). Players toggle every time slot they can play (with `Any Time` and `Clear` shortcuts), seeing both Sydney (`AEDT`/`AEST`) and local Discord times alongside who signed up for each slot. `#pugbot`'s queue embed displays a 1-line link to the open poll or confirmed time. Once a slot hits high confidence (`confident_rsvps`, default `18`) or leads at `announce_before_minutes` (`60m`) with `>= min_rsvps` (`14`), the bot announces it, creates a **`Planned Highlander PUG`** Discord Scheduled Event, and sends a pre-start reminder (`15m` before). When `#pugbot` reaches `live_event_min_players`, `LiveEventManager` **adopts and starts that same Scheduled Event** (preserving Interested users), and once all 18 players pass Ready-Up the slot is marked started (closing the poll if no later slots remain). Hosts can click **Ping for Fills** on either the poll or `#pugbot`'s queue embed—or run `/pug fills`—posting into `#pug-announcements` with a shared per-guild cooldown (queue pings also directly mention poll players who marked availability within `fill_match_window_minutes`, default `45m`, excluding anyone already queued or in a live match). Active polls persist in `data/plans.json` with persistent views across bot restarts.
- **Always-On Self-Starting Queue (`0/18`) & Next Queue While Live:** Configure `pug_channel_id` in `settings.toml` (or run `/pug setup`) so players can join anytime without a host starting a session. As soon as a match goes **Live**, a **Next Highlander PUG** queue automatically opens right below it in the same channel so players who aren't in the live match can add up early (live match players cannot join). If the next queue fills to `18/18` before the live match ends, it holds until the live match finishes and then automatically starts **Ready-Up**. Stale in-progress messages are cleaned up on startup while archived finished match embeds are preserved.
  - **Presence-Aware Queue Expiry:** Players who are green **Online**, in the **Lobby VC**, or playing **Team Fortress 2** are immune to expiry. Idle/offline players receive a shared **"Still here"** nudge after `90m` (`queue_expire = 5400`) and are removed after a `10m` grace period (`queue_nudge_grace = 600`) if they don't respond.
  - **Live Role & Nickname Sync:** Changes to Discord roles (`Tadpole`, `Experienced`, `Captain Banned`, `⛔<class>`) and nicknames sync live during queue and draft.
  - **Lobby VC Status & Live Discord Scheduled Events:** Displays the current queue count and PUG phase in the Lobby VC status subtitle (restoring it if Discord clears it when the VC empties) and automatically manages a live Discord Scheduled Event once the queue reaches `live_event_min_players` (default `6`).
- **CS:GO-Style Ready-Up (2m) with Auto-Ready (5m):** Pings unready players with **Ready** / **Not Ready** buttons. After clicking **Join** or **Ready**, players are automatically pre-readied if Ready-Up triggers within `5m` (`auto_ready = 300`, never self-extended; cleared on Leave, Not Ready, idle expiry, or PUG start) and omitted from Ready-Up pings (skipping straight to Map Vote/Mode Vote if all 18 are auto-readied). Declining immediately drops that player and reopens the queue; timing out drops all unready players while keeping ready players queued.
- **Auto-Mode by Tadpole Count (or Optional Mode Vote):** By default (`mode_vote = false`), Ready-Up skips straight to Map Vote and selects **🔒 Restricted** when `1–4` Tadpoles are in the PUG (configurable via `restricted_max_tadpoles`), or **🔓 Unrestricted** when there are `0` or `5+` Tadpoles. Set `mode_vote = true` in `settings.toml` (or `/pug start mode_vote:true`) to run a 30s **🔒 Restricted** vs **🔓 Unrestricted** vote instead (ties default to **Unrestricted**).
- **Weighted Map Vote (30s) with Soft Recency Decay & Map Cards:** Runs right before Captain Volunteer so captains and players know the map before drafting. AU HL map pool (`cp_steel_f12`, `koth_ashville_final1`, `koth_cascade_rc1a`, `koth_product_final`, `koth_proot_b6c-alt2`, `pl_swiftwater_final1`, `pl_upward_f12`, `pl_vigil_rc10`). Every player's vote adds proportional odds to a weighted draw (ending early only once all players vote), while recently played maps carry soft recency decay (`0.5×` → `0.75×` → `1.0×`, configurable via `map_vote_recency_weights` and persisted per guild in `data/history.json`). Renders full-width 2×2 map-card strips with live percentages, recency badges, local/cached URL map thumbnails (`assets/maps/` or `[maps.thumbnails]`), and a draw-result banner on the **Captains** and **Live** embeds.
- **Captain Volunteer (1m) + Random Fallback:** Up to 2 eligible non-Tadpole volunteers (Tadpoles and `Captain Banned` players cannot volunteer; random fallback prefers eligible non-Tadpoles, then Tadpoles, before `Captain Banned` players). The lower-tier captain (`Tadpole < Neither < Experienced`) gets **BLU** (first pick); equal tiers are randomized.
- **Snake / Alternating Draft with Cross-Team Overlap:**
  - **Configurable Order:** Defaults to **Snake** (`A B B A A B B A ...`) via `draft_order = "snake"` (or `"alternating"` for `A B A B ...`), displayed with a visual pick-order progress bar. In **Restricted** snake drafts with an odd number of Tadpoles, the team taking the extra Tadpole restarts the snake for the remaining players.
  - **Captain Class Pick (120s):** Both captains pick their classes first (captains are not subject to `⛔<class>` bans; random legal auto-pick on timeout).
  - **Overlapped Draft & Class Selection:** While one team's drafted player chooses their class (`90s` timer → `90s` Captain Override → random legal auto-pick), the opposite captain can already draft their next player (`120s` timer → auto-draft prioritizing `Experienced → Neither → Tadpole`). Drafting pauses only if the next picking team still has its own pending class pick, or in Restricted mode while a Tadpole is still selecting their class after all Tadpoles are drafted. Single remaining classes and the final unpicked player are assigned automatically.
  - **Tadpole Rules:** Tadpoles cannot pick **Demoman** or **Sniper** in *both* Restricted and Unrestricted PUGs (unless a host runs `/pug start allow_tadpole_demo_sniper:true`).
  - **Restricted Class Bans (`⛔<class>`):** In Restricted mode, drafted non-Tadpoles cannot pick classes they are banned from if a Tadpole is currently playing that class on either team. Captains see `⭐` (strong open class) and `⛔` (active Tadpole ban) hints while drafting.
  - **Pick Priority:** In Restricted PUGs, all **Tadpoles** are drafted first; in both modes, **previous-map Medics** (`🛡️ Med Priority`, persisted in `data/history.json`) are drafted next.
- **`au.serveme.tf` Booking, SDR/STV, RCON Reuse & `logs.tf` Match-End Detection:**
  - Auto-selects `ozfortress_hl_koth` (`koth_*`) or `ozfortress_hl_stopwatch` (`pl_*`/`cp_*`), optional server name preference (`preferred_server_prefix`), and `tournament_readymode`.
  - Provides an ephemeral **Connect** button (with both **Direct** and Valve **SDR** connect strings once booted), optional participant DMs (`dm_connect = true`, disabled by default), and public **STV** / **STV (SDR)** links on the Live embed.
  - Moves players from Lobby VC → BLU / RED VCs on live, and returns BLU / RED VC players back to Lobby VC when the match ends.
  - Applies a unique `logstf_title` via RCON and automatically detects match completion via:
    1. **`logs.tf` API** (primary — detects match finish even if players stay on the server and posts the `logs.tf` link in the archived **🏁 Finished** embed),
    2. **`au.serveme.tf` reservation expiry**, and
    3. **RCON `status` empty-server fallback** after the start grace period.
  - Keeps the server alive between PUGs for RCON reuse (`exec` + `changelevel`) when `reuse_server = true`, or releases it automatically when `reuse_server = false`, then immediately reopens the queue.
- **Custom TF2 Class Emojis:** Enable `class_emoji_mode = true` in `settings.toml` to render custom server emojis (`:scout:`, `:soldier:`, `:pyro:`, `:demo:`, `:heavy:`, `:engi:`, `:medic:`, `:sniper:`, `:spy:`) in rosters, draft hints, and dropdowns.
- **`tf2esports.com` Live PUG Listing:** Posts the configured PUG channel's queue count, phase, and live map to `tf2esports.com` every 30s (no player names, server IPs, or passwords). Enabled by default when `dev_mode = false` and configurable under `[tf2esports]` in `settings.toml` (`enabled`, optional `invite_url`, `region`, `format`).

## Slash Commands & Roles

### Slash Commands

| Command | Access | Description |
| --- | --- | --- |
| `/pug setup` | Pug Hosts / Admin | Bind the current channel for self-starting PUGs and open a queue |
| `/pug plan` | Pug Hosts / Admin | Post a PUG time poll to check player availability |
| `/pug fills` | Pug Hosts / Admin | Ping for fills for the current PUG queue in `#pug-announcements` |
| `/pug start [allow_tadpole_demo_sniper] [mode_vote]` | Pug Hosts / Admin | Open a new queue if none is active (never overwrites a live match), or toggle the Tadpole Demo/Sniper or Mode Vote overrides on an open queue |
| `/pug cancel [target]` | Pug Hosts / Admin | Cancel an active PUG (`target: Live Match` or `Next Queue` required when both are active; cancelling a live match skips history and unblocks the next queue) |
| `/pug end` | Pug Hosts / Admin | End the live PUG, return VC players, save Medics, and promote/reopen the next queue |
| `/pug end_server` | Pug Hosts / Admin | Release the active `au.serveme.tf` reservation (and end any live PUG) |
| `/pug sub <out_player> <in_player> [target]` | Pug Hosts / Admin | Substitute a player (`target: Live Match` or `Next Queue` required when both are active; subbing a queued player into the live match removes them from the next queue) |
| `/pug force_class <player> <tf2_class>` | Pug Hosts / Admin | Assign or swap a drafted player's TF2 class |
| `/pug history` | Everyone | Show previous-map Medics and recent maps with recency decay weights |
| `/pug sim_fill` | Pug Hosts / Admin | Fill remaining queue slots with simulated players (`dev_mode = true` only) |

### Discord Roles

Role names and prefixes are configurable under `[roles]` in `settings.toml`:

| Role (default) | Purpose |
| --- | --- |
| `Tadpole` | Cannot volunteer as captain; blocked from Demo/Sniper; drafted first in Restricted mode; activates matching `⛔<class>` bans |
| `Experienced` | Higher captain tier (lower tier gets BLU first pick) and auto-draft fallback priority |
| `Pug Hosts` | Can use host slash commands and **End PUG** / **End Server** buttons (in addition to Administrators) |
| `Pugger` | Optional role pinged when posting `/pug plan` polls or clicking **Ping for Fills** (configured via `[planner].ping_role`) |
| `Captain Banned` | Cannot volunteer as captain and excluded from random captain selection (unless no non-banned players remain) |
| `⛔<class>` | Restricted-mode class ban when a Tadpole plays that class (e.g., `⛔scout`, `⛔demo`, `⛔sniper`; supports aliases like `solly`, `engie`, `med`) |

## Setup

**Requirements:** Python **3.11+**

### 1. Create the Discord Bot
1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → **Bot**.
2. Copy the **Bot Token**.
3. Under **Privileged Gateway Intents**, enable:
   - **Server Members Intent** (required to read `Tadpole`, `Experienced`, `Pug Hosts`, `Captain Banned`, and `⛔<class>` roles and sync role updates).
   - **Presence Intent** (required to detect green Online status and Team Fortress 2 activity for queue expiry immunity).
4. Under **OAuth2 → URL Generator**, select `bot` and `applications.commands`, and grant:
   - `Send Messages`, `Embed Links`, `Attach Files`, `Read Message History`
   - `Move Members` (for Lobby ↔ BLU/RED VC auto-move)
   - `Manage Channels` / `Set Voice Channel Status` (for live Lobby VC status subtitles)
   - `Manage Events` / `Create Events` (for auto-managed live Discord Scheduled Events)
   - `Create Instant Invite` (optional — for `tf2esports.com` listing when no vanity URL or `[tf2esports].invite_url` is set)
5. Invite the bot to your server.

### 2. Get your `au.serveme.tf` API Key
1. Log into [https://au.serveme.tf](https://au.serveme.tf) with Steam.
2. Open your account settings and copy your AU region API key.

### 3. Install & Configure

**Linux / macOS:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
cp settings.example.toml settings.toml
```

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
Copy-Item .env.example .env
Copy-Item settings.example.toml settings.toml
```

- Put your secrets (`DISCORD_TOKEN`, `SERVEME_API_KEY`) in `.env`.
- Put all non-secret settings (channel IDs, role names, timers, `draft_order`, map pool, `reuse_server`, `dm_connect`, `live_event_min_players`, `class_emoji_mode`, `team_size`, `dev_mode`, `mock_serveme`) in `settings.toml`.

> **Tip for solo testing:** Set `team_size = 2`, `dev_mode = true`, and `mock_serveme = true` in `settings.toml` to test the entire PUG flow solo with `/pug sim_fill` without booking a real `au.serveme.tf` server.

### 4. Run the Bot
```bash
python -m tf2_pug_bot.main
```
*(or `tf2-hl-pug-bot` when the virtual environment is active)*

### 5. Run Tests
```bash
pytest -v
```
