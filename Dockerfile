# syntax=docker/dockerfile:1.7
FROM denoland/deno:bin-2.9.10 AS deno_bin

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    XDG_CACHE_HOME=/tmp/cache

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        libopus0 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno JS runtime required on PATH for yt-dlp YouTube extraction
COPY --from=deno_bin /deno /usr/local/bin/deno

RUN groupadd --gid 1000 botuser \
    && useradd --uid 1000 --gid botuser --create-home botuser \
    && mkdir -p /app /tmp/cache \
    && chown -R botuser:botuser /app /tmp/cache

WORKDIR /app

# Install dependencies before copying code for faster rebuilds
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt

COPY --chown=botuser:botuser . .

USER botuser

CMD ["python", "-m", "bot.main"]