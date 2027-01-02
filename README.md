<p align="center">
  <img src="docs/images/Readme/banner.png" alt="botSpud" width="800">
</p>

<p align="center">
  <strong>Self-hosted Discord music bot with optional Seerr, Sonarr, and Radarr integration, live request tracking, and in-Discord configuration.</strong>
</p>

<p align="center">
  Built with <strong>Python</strong>, <strong>using discord.py</strong> and <strong>yt-dlp</strong>. AI assisted with development and this project has not undergone a formal third-party security audit.
</p>

---

## Features

### Music Playback
- **YouTube streaming via `yt-dlp` + Deno + FFmpeg** with automatic audio reconnect options and lazy stream URL extraction.
- **Smart YouTube URL parsing** across `youtube.com`, `m.youtube.com`, `music.youtube.com`, `youtu.be`, and `youtube-nocookie.com` — handles videos, shorts, live links, embeds, and playlists while distinguishing auto-generated `RD` radio mixes from finite curated `RDCLAK` playlists.
- **Interactive player card** Music progress bar (~5 second delay), play/pause, stop, skip or back, displaying up to 10 upcoming tracks and loop/shuffle controls, with optional bottom-pinning to keep the active player as the most recent chat message, so it does not get lost.
- **Persistent playlists & session recaps** stored locally in SQLite (`/app/data/playlists.db`).
- **Optional cookie support** (`YTDLP_COOKIES_FILE`) if YouTube rate-limits or blocks your server IP.

**Interactive Player Card**

<p>
  <img src="docs/images/Readme/player.png" alt="Interactive music player card" width="520">
</p>

**YouTube URL & Playlist Parsing**

<p>
  <img src="docs/images/Readme/url-parsing.png" alt="Smart YouTube URL and playlist parsing" width="520">
</p>

**Session Recap**

<p>
  <img src="docs/images/Readme/session-recap.png" alt="Music session recap" width="520">
</p>

### Media Stack Integration *(Optional)*
> **No `*arr` stack required.** Only `DISCORD_TOKEN` is needed to start. Seerr, Sonarr, and Radarr can be left unconfigured — or disabled entirely — to run `botSpud` strictly as a music bot.

- **Media requests via Seerr (`/request`)** — routes requests through Seerr (`/api/v1/request`) for TMDB/TVDB matching, quotas, duplicate checks, and HD vs. 4K routing.
- **Upcoming releases (`/upcoming`)** — pulls calendar/schedule data directly from Sonarr v4 and Radarr v6 (`/api/v3`).
- **Live Seerr request polling** — periodically polls Seerr (`GET /api/v1/request?take=10&sort=added&sortDirection=desc`) for requests submitted via Discord or the Seerr web UI. On startup, the latest request ID is recorded without reposting old requests.
- **In-place progress embeds** — displays a step flow (`Requested → Approved → Downloading → Available`), an 18-block progress bar, title/synopsis, box art thumbnail, quality (`Standard` / `4K`), TV seasons, ETA, and importing/paused/warning states (tracks up to 25 concurrent active requests and only edits when values change).
- **Direct queue sync** — queries Radarr/Sonarr `/api/v3/queue` (`pageSize=100`) to avoid Seerr's 10-item queue sync cap, falling back to Seerr's `downloadStatus` / `downloadStatus4k` (using `status4k` / `downloadStatus4k` for 4K requests).

**Live Seerr Request Tracking**

<p>
  <img src="docs/images/Readme/seerr-requests.png" alt="Live Seerr request progress embed" width="520">
</p>

### In-Discord Configuration
- Edit runtime settings straight from Discord with `/config` — persisted in `/app/data/config.json` across container rebuilds.
- Control idle disconnect timeout, empty-channel auto-leave, queue limits, default volume, private vs. public command replies, inline vs. bottom-pinned player card, and media notification defaults.

**Server Configuration Embed (`/config get`)**

<p>
  <img src="docs/images/Readme/config.png" alt="Server configuration embed from /config get" width="520">
</p>

### Local AI Integration *(Optional)*
> **Disabled by default — zero cloud AI.** `AI_ENABLED` defaults to `false`, and the bot tries to enforces a local-network-only guard so no prompts or server data can be sent to external cloud AI APIs.

- **Compatible local endpoints** — connects to `/v1/models` and `/v1/chat/completions` using the bot's shared `aiohttp` session (no extra Python dependencies). Works with most AI hosting services.
- **LAN-only validation** — A check is made before connecting to an AI services if this is a local AI model or external cloud hosted. This is an attempt to prevent any cloud hosted AI bots from being used.
- **`@mention` chat with default intents** — mention the bot in any text channel to ask a question without enabling the privileged Message Content Intent. Handles stripping the `@bot` tag and `<think>...</think>` blocks from reasoning models, disables outgoing pings (`AllowedMentions.none()`), enforces a 5-second per-user cooldown and single-request inference lock, shows a typing indicator, and splits replies past 1,950 characters.
- **Non-blocking startup check & auto-reconnect** — tests `/v1/models` after startup without blocking bot launch, logs the verified endpoint, active/auto-selected model, and latency (or clear warning/error details), and attempts a throttled auto-reconnect (15-second cooldown) if the LLM host comes online later.
- **Live diagnostics & `/config get` visibility** — admin-only `/ai status` runs a live connection test, and `/config get` displays a **Local AI** section showing connection status, active or configured model, endpoint, and last error (or `Disabled` when turned off).

#### Local AI Environment Variables
New Local AI specific environment variables are availabe in the .env.example

#### Model & Host Tips
- **Fast non-reasoning models work best for Discord chat.** Models such as `gemma3:12b` start replying immediately without spending your token budget on hidden thinking output. Keep `AI_MAX_TOKENS` around `256`–`512` for snappy replies.

---

## Commands

### Music & Media Commands
| Command | Description |
| --- | --- |
| `/play` | Stream a song or YouTube link/playlist into your voice channel. |
| `/skip` | Skip the currently playing track. |
| `/queue` | View the current track queue. |
| `/stop` | Stop playback and clear/leave as configured. |
| `/playlist` | Manage persistent playlists stored in SQLite. |
| `/request` | Search and request movies/shows through Seerr (with confirmation UI). *(Requires Seerr)* |
| `/upcoming` | View upcoming releases from Sonarr and Radarr. *(Requires Sonarr/Radarr)* |
| `/ai status` | Displays local AI status, in refrence to the bot |

### Configuration Commands (`/config` — Administrator Only)
| Subcommand | JSON Key | Default | Description |
| --- | --- | --- | --- |
| `/config get` | — | — | Show the current server configuration embed (`Media & Requests`, `Voice & Playback`, `Chat & Display`). |
| `/config idle-timeout` | `idle_timeout_seconds` | `180` | Seconds to stay idle in a voice channel before leaving (`0`–`3600`, `0` = disabled). |
| `/config leave-if-empty` | `leave_if_empty` | `Yes` (`true`) | Automatically disconnect when no listeners remain in the voice channel. |
| `/config queue-limit` | `max_queue_size` | `50` | Maximum queued songs (`1`–unlimited; `0` = unlimited). |
| `/config default-volume` | `default_volume` | `100` | Starting volume percentage (`1`–`100`). |
| `/config private-responses` | `ephemeral_responses` | `Yes` (`true`) | Keep command thinking states and replies private to the caller (`Yes`) or public (`No`). |
| `/config keep-player-bottom` | `keep_player_at_bottom` | `Yes` (`true`) | Move the active player card to the bottom of chat (`Yes`) or update it inline (`No`). |

Media configuration defaults are also stored in `config.json`:
- `seerr_request_channel_id` (falls back to `SEERR_REQUEST_CHANNEL_ID` / `0`)
- `seerr_poll_seconds` (falls back to `SEERR_POLL_SECONDS` / `60`; clamped to a minimum of 5 seconds in the polling loop)
- `default_upcoming_days` (default `7`)
- `allow_4k_requests` (default `true`)

---
 
## Setup

### 1. Create the Discord Application & Bot
1. Open the [Discord Developer Portal](https://discord.com/developers/applications) → **Applications** → **New Application**.
2. Go to **Bot**, generate a **Bot Token**, and copy it. *(Leave privileged intents off — standard slash commands and voice playback use default intents.)*
3. Go to **OAuth2 → URL Generator**:
   - **Scopes:** `bot`, `applications.commands`
   - **Bot Permissions:** `Send Messages`, `Embed Links`, `Connect`, `Speak`, `Use Voice Activity`
4. Open the generated invite URL to add the bot to your Discord server.

### 2. Clone & Prepare Persistent Storage
```bash
git clone [https://github.com/](https://github.com/)<your-username>/botSpud.git
cd botSpud
cp .env.example .env

# Create data and cookies folders matching the container's non-root botuser (UID/GID 1000)
mkdir -p data cookies
sudo chown -R 1000:1000 data cookies
sudo chmod 700 cookies
```

### 3. Configure `.env`
Open `.env` (copied from `.env.example`) and fill in your values. Only `DISCORD_TOKEN` is required to boot; `MEDIA_ENABLED`, `SEERR_*`, `SONARR_*`, `RADARR_*`, and `YTDLP_COOKIES_FILE` are all optional. If you use YouTube cookies, drop `cookies.txt` into `./cookies/` and set `YTDLP_COOKIES_FILE=/cookies/cookies.txt`.

#### Environment Variable Rules
- **No spaces around `=`** and **no quotes** needed around tokens, keys, or URLs.
- **No trailing slash** on service URLs (use `:8989`, not `:8989/`).
- **Leave unused optional variables blank** after `=` — do not write `none` or `null`.
- **Same Docker network:** Use container/service names (`http://seerr:5055`, `http://sonarr:8989`, `http://radarr:7878`) and attach the bot to the same external Docker network as your `*arr` stack.
- **Different host/LAN:** Replace hostnames with the server's LAN IP or internal reverse-proxy URL.

### 4. Configure `docker-compose.yml`
```yaml
services:
  botspud:
    build: .
    container_name: botSpud
    restart: unless-stopped
    env_file:
      - .env
    volumes:
      # Mounted read-write as a folder so yt-dlp can refresh cookies without inode errors
      - ./cookies:/cookies
      - ./data:/app/data
```

### 5. Build & Start
```bash
docker compose up -d --build
docker compose logs -f
```
Once the logs report `Logged in as ...` and `Synced X slash commands`, the bot is ready to use in Discord.

---

## Music-Only Mode

To run `botSpud` strictly as a music bot without Seerr, Sonarr, or Radarr:
1. Supply only `DISCORD_TOKEN` (and optional `YTDLP_COOKIES_FILE`) in `.env`.
2. Leave all `SEERR_*`, `SONARR_*`, and `RADARR_*` variables blank.
4. Set `MEDIA_ENABLED=false` in `.env` so `/request`, `/upcoming`, and media config options are not registered.

---

## Updating & Maintenance

- **After changing `.env`:** Recreate the container so updated environment variables are loaded (`docker compose restart` keeps old `.env` values):
  ```bash
  docker compose up -d
  ```
- **After pulling code updates:** Rebuild the image:
  ```bash
  git pull
  docker compose up -d --build
  ```
- **Syntax check before rebuilding** (if Python is available locally):
  ```bash
  python3 -m py_compile bot/config_store.py bot/main.py bot/cogs/config.py
  ```

---

## Troubleshooting

- **YouTube `403` / bot-check errors:** Export Netscape-format cookies to `./cookies/cookies.txt`, set ownership and permissions (`sudo chown 1000:1000 cookies/cookies.txt && sudo chmod 600 cookies/cookies.txt`), keep the `./cookies:/cookies` mount read-write (no `:ro`, since `yt-dlp` writes refreshed cookies), and set `YTDLP_COOKIES_FILE=/cookies/cookies.txt`. Mounting the folder lets you overwrite `cookies/cookies.txt` later without inode mismatches, `Device or resource busy` errors, or restarting the container.
- **Why not Alpine Docker images?** Deno requires `glibc`, so the Dockerfile uses Debian (`python:3.12-slim`) rather than Alpine (`musl`).
- **Slash commands don't appear immediately:** Global command sync can take up to an hour (or press `Ctrl+R` in Discord to refresh your client).
- **Permission errors writing to `/app/data` or `/cookies`:** Confirm the host `./data` and `./cookies` directories are owned by UID/GID `1000:1000` (`sudo chown -R 1000:1000 data cookies`).

---

## Upcoming Features

- **Locally hosted LAN web dashboard** for viewing bot status and settings from the local network.
- **Stat collection** to track usage metrics (such as messages, songs played, and command counts) persistently.
- `/help` and `/help max` commands (including DMing the full command guide to the caller).
- `/sessionhistory` command to view past listening sessions.
- `/playlist update` command to pull new tracks added to the original YouTube playlist URL.
- `/random` command to pick and suggest a random movie to watch.
- Improved Seerr request viewer. *(In the works)*
- Status chat for Seerr, Sonarr, Radarr, jellyfin, etc...
- Full multi-server compatibility.
- Watch party options and tools *(TBD)*.
- Jellyfin integration *(TBD)*.
- ~~Local AI LLM chat integration.~~ *(Done - Added in v1.1.0)*
- ~~Published Docker image on a container registry (e.g., GHCR) for pull-based deploys.~~ *(Done - through Github)*
- Local AI - add suggestions for music
- Local AI - add make radio command
- Local AI - recommend movies based on movie title or library

---

## Documentation

Please see 

[Contributing](CONTRIBUTING.md).
[Security](SECURITY.md).
[Changelog](CHANGELOG.md).
[AI Disclosure](AI_DISCLOSURE.md).

---
## License

This project is licensed under the [MIT License](LICENSE).