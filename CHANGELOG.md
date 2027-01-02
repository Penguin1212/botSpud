# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.1.0] - 2027-01-01

### Added
- Optional local LLM integration (`bot/cogs/ai.py`, `AICog`) gated behind `AI_ENABLED` (defaults to `false`) using OpenAI-compatible `/v1/models` and `/v1/chat/completions` endpoints, reusing the shared `aiohttp` session with no new Python dependencies
- `is_ai_enabled()` environment toggle helper in `bot/config_store.py` matching the `is_media_enabled()` pattern
- Local-network-only endpoint validation that resolves hostnames (including Docker service names) and blocks public IPs and external cloud AI domains, allowing only private LAN (RFC1918), loopback, and link-local addresses
- `@mention` chat listener (`on_message`) working without the privileged Message Content Intent, with `<think>...</think>` stripping for reasoning models, `AllowedMentions.none()` ping protection, 5-second per-user cooldown, single-request inference lock, typing indicator, message chunking (at 1,950 characters), and throttled auto-reconnect (15-second cooldown)
- Non-blocking startup connection check logging the verified endpoint, active/auto-selected model, and latency (or warning/error details)
- Admin-only `/ai status` slash command to test the local LLM connection live and display status, endpoint, model, latency, and last error
- Local AI environment variables for `.env` and `.env.example`: `AI_ENABLED`, `AI_BASE_URL`, `AI_MODEL`, `AI_API_KEY`, `AI_TIMEOUT_SECONDS`, `AI_MAX_TOKENS`, and `AI_SYSTEM_PROMPT`

### Changed
- `bot/main.py`: added `AI_EXTENSIONS`, conditionally loaded `bot.cogs.ai` inside `setup_hook()` when `AI_ENABLED` is enabled, and updated startup disabled-mode logs to track `MEDIA_ENABLED` and `AI_ENABLED` independently
- `bot/cogs/config.py`: added a **Local AI** section to `/config get` showing live connection status, active or configured model, endpoint, and last error when disconnected (or `Disabled` when `AI_ENABLED=false`), and updated the embed footer to display `• Media disabled` instead of `• Music-only mode` when AI is enabled while media is off
- docker-compose.yml udpated to use bot spud package. Allowing people to pull the image and update quicker
- changed the readme sections for deplying and updating

## [1.0.0] - 2027-01-01

### Added
- Self-hosted Discord music bot built with Python 3.12, `discord.py` 2.7.1, `yt-dlp`, Deno, and FFmpeg
- Discord DAVE E2EE voice support with `davey` pinned below `0.2.0`
- YouTube video and playlist parsing
- Interactive music player card with progress updates, queue preview, loop/shuffle controls, and optional bottom-pinning
- Persistent SQLite playlists (`/playlist`) and music session recaps saved under `/app/data`
- In-Discord server configuration (`/config`) persisted in `/app/data/config.json`
- Optional Seerr, Sonarr, and Radarr integration (`/request`, `/upcoming`, live request polling, and `MEDIA_ENABLED=false` music-only mode)
- Non-root Docker image (UID/GID `1000`) with read-write `./cookies:/cookies` and `./data:/app/data` volume mounts
- MIT License, README documentation, and `.env.example` template