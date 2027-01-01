# AI Disclosure

**botSpud** is a personal, self-hosted project designed, configured, tested, and maintained by me. I used **Gemini** as a development assistant while building it.

## How AI Was Used

Gemini helped with:
- Drafting and refactoring Python code (`discord.py` cogs, SQLite storage, and API integrations)
- Troubleshooting errors and edge cases (such as `yt-dlp` extraction and playlist handling)
- Writing and polishing Dockerfile, Compose, and documentation templates

## Human Ownership & Testing

I chose the features, architecture, and integrations, and manually tested changes in my own Discord server and self-hosted environment before publishing them.

I rely primarily on runtime testing and community feedback, this project has not undergone a formal third-party security audit.

## Runtime Privacy (No Cloud AI)

AI tools were used **only during development**. The running `botSpud` container does **not** connect to Gemini or any other cloud AI API, and no Discord messages, voice audio, playlists, or server data are sent to an AI service.

A future optional local LLM integration is listed on the roadmap, but is not currently implemented. Once implemeted, it will be fully optional and only interface with localy hosted LLMs, with no way to enter the API for cloud AI.

## Security & Contributions

- Container runs as non-root `botuser` (UID/GID `1000`) with secrets kept outside Git and Docker images via `.env` and volume mounts.
- Dependencies are tracked and updated via Dependabot (keeping compatibility pins such as `davey<0.2` where required).
- Code reviews, bug reports, and pull requests are genuinely welcome — if you spot a cleaner pattern or potential bug, please open an issue or PR.
- For security issues, see [SECURITY.md](SECURITY.md).