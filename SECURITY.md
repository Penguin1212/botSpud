# Security Policy

## Supported Versions

Only the latest release on `main` receives security updates.

| Version | Supported |
| ------- | --------- |
| Latest (`main` / latest tag) | Yes |
| Older tags | No |

## Reporting a Vulnerability

If you discover a security vulnerability in **botSpud**, please **do not** open a public GitHub issue or Pull Request.

Instead, report it privately using GitHub's **Security** tab on this repository:
1. Open the **Security** tab.
2. Click **Report a vulnerability**.
3. Describe the issue, affected component, reproduction steps, and potential impact.

Please allow a reasonable amount of time to investigate and release a fix before disclosing the issue publicly.

## Security Practices for Self-Hosters

- **Never expose secrets:** Keep `.env`, Discord tokens, Seerr/Sonarr/Radarr API keys, and `cookies/cookies.txt` out of Git and Docker images.
- **Rotate compromised credentials immediately:** If a token, API key, or cookie file is ever pushed to a repository, revoke and regenerate it right away.
- **Non-root container:** The container runs as `botuser` (UID/GID `1000`). Keep `./cookies` restricted (`chmod 700 cookies` and `chmod 600 cookies/cookies.txt`).
- **Keep dependencies updated:** Rebuild images periodically so `yt-dlp`, Python, and base OS packages pick up security patches.