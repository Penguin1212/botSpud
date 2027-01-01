# Contributing to botSpud

Thanks for your interest in contributing to **botSpud**. Bug reports, documentation fixes, and pull requests are welcome.

## Reporting Bugs & Suggesting Features

Open an issue on GitHub and include:
- What happened vs. what you expected
- Steps to reproduce the issue
- Relevant container logs (`docker compose logs --tail=50`) — **scrub tokens, API keys, cookies, and personal server IDs before posting**
- Whether you are running in music-only mode or with Seerr/Sonarr/Radarr enabled

> For security vulnerabilities, **do not** open a public issue. See [SECURITY.md](SECURITY.md).

## Development Setup

1. Fork the repository and clone your fork.
2. Create a new branch from `main` (for example, `fix/playlist-pagination` or `feat/help-command`).
3. Copy `.env.example` to `.env` and fill in your test credentials. Never commit `.env`, `cookies/`, or `data/`.
4. Run a quick syntax check before rebuilding:
   ```bash
   python3 -m py_compile bot/main.py bot/config_store.py bot/playlist_store.py bot/cogs/*.py
   ```
5. Build and test your changes with Docker Compose:
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

## Guidelines

- **Keep secrets out of Git:** Never commit `.env`, API keys, Discord tokens, `cookies/`, or `data/`.
- **Respect the `davey` pin:** Keep `davey==0.1.7` (below `0.2.0`) in `requirements.txt` until a `discord.py` release newer than `2.7.1` supports `davey` `0.2.x`.
- **Keep optional integrations optional:** Changes should not break music-only mode (`MEDIA_ENABLED=false`).
- **Update docs when behavior changes:** Update `README.md` and the `[Unreleased]` section of `CHANGELOG.md` when adding commands, environment variables, or `/config` options.
- **Keep PRs focused:** One feature or fix per pull request makes review faster.