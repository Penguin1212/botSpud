# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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