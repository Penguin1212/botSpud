import asyncio
import datetime as dt
import logging
import os

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from bot.config_store import get_setting

log = logging.getLogger("mediabot.media")

SONARR_COLOR = discord.Color(0x35C5F4)  # Sonarr blue
RADARR_COLOR = discord.Color(0xFFC230)  # Radarr gold
MAX_EMBED_DESC = 2800  # Keeps two embeds safely under Discord's 6,000-char total limit
MAX_ACTIVE_REQUESTS = 25
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)


def _is_ephemeral() -> bool:
    return bool(get_setting("ephemeral_responses", True))


def _truncate(text: str, limit: int = 40) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _parse_iso_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return None


def _parse_date(value: str | None) -> dt.date | None:
    if not value or len(value) < 10:
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def _format_day_header(target: dt.date | None, today: dt.date) -> str:
    if target is None:
        return "**__Date TBA__**"
    short_date = f"{target.strftime('%a, %b')} {target.day}"
    delta = (target - today).days
    if delta == 0:
        return f"**__Today • {short_date}__**"
    if delta == 1:
        return f"**__Tomorrow • {short_date}__**"
    return f"**__{short_date}__**"


def _format_short_range(start: dt.date, end: dt.date) -> str:
    return f"{start.strftime('%b')} {start.day} – {end.strftime('%b')} {end.day}"


def _error_embed(title: str, message: str) -> discord.Embed:
    return discord.Embed(title=title, description=f"⚠️ `{message}`", color=discord.Color.red())


def _compose_grouped_description(
    summary_line: str,
    entries: list[tuple[dt.date | None, str]],
    today: dt.date,
) -> str:
    parts = [summary_line]
    current_len = len(summary_line)
    current_date: dt.date | None = None
    seen_any = False
    shown = 0
    total = len(entries)

    for entry_date, line in entries:
        if not seen_any or entry_date != current_date:
            header = _format_day_header(entry_date, today)
            extra = f"\n\n{header}\n{line}"
        else:
            extra = f"\n{line}"

        # Reserve room for a potential overflow line
        if current_len + len(extra) > MAX_EMBED_DESC - 80:
            break

        parts.append(extra)
        current_len += len(extra)
        current_date = entry_date
        seen_any = True
        shown += 1

    remaining = total - shown
    if remaining > 0:
        noun = "item" if remaining == 1 else "items"
        parts.append(f"\n\n-# …and {remaining} more {noun} (try a shorter day range).")

    return "".join(parts)


# --- Seerr request tracking helpers ---

def _make_progress_bar(pct: float, length: int = 18) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * length))
    return "▓" * filled + "░" * (length - filled)


def _format_request_flow(stage: str) -> str:
    if stage == "declined":
        return "~~Requested~~ → ❌ **Declined**"
    if stage == "failed":
        return "~~Requested~~ → ⚠️ **Failed**"

    steps = (
        ("pending", "Requested"),
        ("approved", "Approved"),
        ("downloading", "Downloading"),
        ("available", "Available"),
    )
    stage_idx = {
        "pending": 0,
        "approved": 1,
        "processing": 2,
        "downloading": 2,
        "importing": 2,
        "partial": 3,
        "available": 3,
    }.get(stage, 0)

    parts: list[str] = []
    for idx, (_, label) in enumerate(steps):
        if stage == "partial" and idx == 3:
            parts.append("**`◐ Partial`**")
        elif stage == "available" and idx == 3:
            parts.append("**`✓ Available`**")
        elif idx < stage_idx:
            parts.append(f"`✓ {label}`")
        elif idx == stage_idx:
            if stage == "importing":
                parts.append("**`● Importing`**")
            elif stage == "processing":
                parts.append("**`● Searching`**")
            else:
                parts.append(f"**`● {label}`**")
        else:
            parts.append(f"`○ {label}`")

    return " → ".join(parts)


def _format_eta(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None

    days = 0
    time_part = value
    if "." in value:
        day_str, rest = value.split(".", 1)
        if day_str.isdigit() and ":" in rest:
            days = int(day_str)
            time_part = rest

    time_part = time_part.split(".", 1)[0]
    parts = time_part.split(":")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return value

    hours, mins, secs = (int(p) for p in parts)
    if days == 0 and hours == 0 and mins == 0 and secs == 0:
        return None

    chunks: list[str] = []
    if days:
        chunks.append(f"{days}d")
    if hours:
        chunks.append(f"{hours}h")
    if mins:
        chunks.append(f"{mins}m")
    if not days and not hours and secs:
        chunks.append(f"{secs}s")
    return " ".join(chunks) or None


def _extract_season_label(req: dict) -> str | None:
    raw_seasons = req.get("seasons")
    if not isinstance(raw_seasons, list) or not raw_seasons:
        return None

    nums: list[int] = []
    for item in raw_seasons:
        if isinstance(item, dict) and isinstance(item.get("seasonNumber"), int):
            nums.append(item["seasonNumber"])
        elif isinstance(item, int):
            nums.append(item)

    if not nums:
        return None

    nums = sorted(set(nums))
    if len(nums) == 1:
        return f"Season {nums[0]}"

    is_contiguous = all(b == a + 1 for a, b in zip(nums, nums[1:]))
    if is_contiguous and len(nums) >= 3:
        return f"Seasons {nums[0]}–{nums[-1]}"

    shown = ", ".join(str(n) for n in nums[:6])
    extra = f" (+{len(nums) - 6})" if len(nums) > 6 else ""
    return f"Seasons {shown}{extra}"


def _summarize_queue_items(items: list[dict]) -> dict | None:
    if not items:
        return None

    total_size = 0.0
    total_left = 0.0
    best_eta: str | None = None
    states: set[str] = set()
    statuses: set[str] = set()

    for rec in items:
        size = float(rec.get("size") or 0)
        left = float(rec.get("sizeleft", rec.get("sizeLeft")) or 0)
        if size > 0:
            total_size += size
            total_left += max(0.0, min(size, left))

        tracked = str(rec.get("trackedDownloadState") or "").strip().lower()
        if tracked:
            states.add(tracked)
        status = str(rec.get("status") or "").strip().lower()
        if status:
            statuses.add(status)

        if best_eta is None:
            raw_eta = rec.get("timeleft") or rec.get("timeLeft")
            best_eta = _format_eta(raw_eta if isinstance(raw_eta, str) else None)

    if total_size <= 0:
        if "importpending" in states or "importing" in states:
            return {"pct": 98.0, "eta": None, "state": "importing"}
        if "queued" in statuses or "delay" in statuses:
            return {"pct": 30.0, "eta": None, "state": "queued"}
        return None

    pct = max(0.0, min(100.0, ((total_size - total_left) / total_size) * 100.0))

    if total_left <= 0 or (
        ("importpending" in states or "importing" in states) and "downloading" not in states
    ):
        state = "importing"
        pct = max(pct, 97.0)
    elif "warning" in statuses or "failed" in statuses:
        state = "warning"
    elif "paused" in statuses and "downloading" not in statuses:
        state = "paused"
    else:
        state = "downloading"

    return {"pct": pct, "eta": best_eta, "state": state}


def _extract_seerr_download(media: dict, is_4k: bool) -> dict | None:
    key = "downloadStatus4k" if is_4k else "downloadStatus"
    items = media.get(key)
    if not isinstance(items, list) or not items:
        return None
    return _summarize_queue_items(items)


class ConfirmRequestView(discord.ui.View):
    def __init__(
        self,
        requester_id: int,
        session,
        seerr_url: str,
        api_key: str,
        media_type: str,
        tmdb_id: int,
        title: str,
        is_4k: bool,
    ) -> None:
        super().__init__(timeout=60)
        self.requester_id = requester_id
        self.session = session
        self.seerr_url = seerr_url
        self.api_key = api_key
        self.media_type = media_type
        self.tmdb_id = tmdb_id
        self.title = title
        self.is_4k = is_4k

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Only the requester can confirm this.", ephemeral=_is_ephemeral()
            )
            return False
        return True

    @discord.ui.button(label="Confirm Request", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        payload = {
            "mediaType": self.media_type,
            "mediaId": self.tmdb_id,
            "is4k": self.is_4k,
        }
        headers = {"X-Api-Key": self.api_key, "Content-Type": "application/json"}
        url = f"{self.seerr_url}/api/v1/request"

        try:
            async with self.session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 201:
                    q_label = " (4K)" if self.is_4k else ""
                    msg = f"Requested **{self.title}**{q_label} via Seerr."
                elif resp.status == 202:
                    # Seerr 3.5+ returns 202 when no seasons are eligible to request
                    msg = f"Nothing new requested for **{self.title}** (`{data.get('message', 'no seasons available')}`)."
                elif resp.status == 409:
                    msg = f"**{self.title}** has already been requested or exists."
                elif resp.status == 400:
                    msg = f"Seerr rejected the request (check if 4K server is configured): `{data}`"
                elif resp.status == 403:
                    msg = "Seerr denied the request (permissions or quota limit)."
                else:
                    msg = f"Seerr returned HTTP {resp.status}: `{data}`"
        except Exception as exc:
            log.exception("Seerr request error")
            msg = f"Failed to reach Seerr: `{exc}`"

        self.stop()
        await interaction.edit_original_response(content=msg, embed=None, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Request cancelled.", embed=None, view=None)


class MediaCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.seerr_url = os.getenv("SEERR_URL", "").rstrip("/")
        self.seerr_key = os.getenv("SEERR_API_KEY", "").strip()
        self.sonarr_url = os.getenv("SONARR_URL", "").rstrip("/")
        self.sonarr_key = os.getenv("SONARR_API_KEY", "").strip()
        self.radarr_url = os.getenv("RADARR_URL", "").rstrip("/")
        self.radarr_key = os.getenv("RADARR_API_KEY", "").strip()

        default_channel = int(os.getenv("SEERR_REQUEST_CHANNEL_ID", "0"))
        default_poll = int(os.getenv("SEERR_POLL_SECONDS", "60"))
        self.request_channel_id = int(get_setting("seerr_request_channel_id", default_channel))
        self.last_request_id: int | None = None
        self.active_requests: dict[int, dict] = {}

        poll_seconds = max(5, int(get_setting("seerr_poll_seconds", default_poll)))
        self.poll_seerr_requests.change_interval(seconds=poll_seconds)

    @app_commands.command(name="request", description="Search and request a movie or TV show via Seerr.")
    @app_commands.describe(
        title="Title to search for",
        media_type="Filter to movie or tv (optional)",
        four_k="Request in 4K (requires a 4K server in Seerr)",
    )
    @app_commands.choices(
        media_type=[
            app_commands.Choice(name="Movie", value="movie"),
            app_commands.Choice(name="TV Show", value="tv"),
        ]
    )
    async def request_media(
        self,
        interaction: discord.Interaction,
        title: str,
        media_type: app_commands.Choice[str] | None = None,
        four_k: bool = False,
    ) -> None:
        if not self.seerr_url or not self.seerr_key:
            await interaction.response.send_message("Seerr is not configured yet.", ephemeral=_is_ephemeral())
            return

        if four_k and not get_setting("allow_4k_requests", True):
            await interaction.response.send_message(
                "4K requests are currently disabled by server config.",
                ephemeral=_is_ephemeral(),
            )
            return

        await interaction.response.defer()
        session = self.bot.http_session
        headers = {"X-Api-Key": self.seerr_key}

        try:
            async with session.get(
                f"{self.seerr_url}/api/v1/search",
                params={"query": title, "page": 1},
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    await interaction.followup.send(f"Seerr search failed (HTTP {resp.status}).")
                    return
                payload = await resp.json()
        except Exception as exc:
            log.exception("Seerr search failed")
            await interaction.followup.send(f"Failed to contact Seerr: `{exc}`")
            return

        wanted = media_type.value if media_type else None
        results = [
            r
            for r in payload.get("results", [])
            if r.get("mediaType") in ("movie", "tv") and (wanted is None or r["mediaType"] == wanted)
        ]

        if not results:
            await interaction.followup.send(f"No matches found for **{title}**.")
            return

        top = results[0]
        m_type = top["mediaType"]
        tmdb_id = top["id"]
        name = top.get("title") or top.get("name") or "Unknown"
        date_str = top.get("releaseDate") or top.get("firstAirDate") or ""
        year = date_str[:4] if len(date_str) >= 4 else "N/A"
        display_title = f"{name} ({year})"
        overview = (top.get("overview") or "No synopsis available.")[:300]

        status_code = (top.get("mediaInfo") or {}).get("status")
        status_note = {
            2: "Already pending approval",
            3: "Already processing / downloading",
            4: "Partially available",
            5: "Already available in library",
        }.get(status_code)

        embed = discord.Embed(
            title=f"{display_title} [{m_type.upper()}]",
            description=overview,
            color=discord.Color.green() if not status_note else discord.Color.gold(),
        )
        if status_note:
            embed.add_field(name="Current Status", value=status_note, inline=False)
        if four_k:
            embed.add_field(name="Quality", value="4K", inline=True)
        embed.set_footer(text=f"TMDB ID: {tmdb_id}")

        view = ConfirmRequestView(
            requester_id=interaction.user.id,
            session=session,
            seerr_url=self.seerr_url,
            api_key=self.seerr_key,
            media_type=m_type,
            tmdb_id=tmdb_id,
            title=display_title,
            is_4k=four_k,
        )
        await interaction.followup.send(
            content="Is this the right title?",
            embed=embed,
            view=view,
        )

    async def _build_sonarr_embed(self, today: dt.date, end_date: dt.date, days: int) -> discord.Embed:
        days_label = "1 day" if days == 1 else f"{days} days"
        footer_text = f"Sonarr • Next {days_label} ({_format_short_range(today, end_date)}) • ✅ Downloaded  ⏳ Waiting"

        if not self.sonarr_url or not self.sonarr_key:
            embed = discord.Embed(
                title="📺 Upcoming TV Shows",
                description="-# *Sonarr is not configured in `.env`.*",
                color=discord.Color.dark_grey(),
            )
            embed.set_footer(text=footer_text)
            return embed

        async with self.bot.http_session.get(
            f"{self.sonarr_url}/api/v3/calendar",
            params={"start": today.isoformat(), "end": end_date.isoformat(), "includeSeries": "true"},
            headers={"X-Api-Key": self.sonarr_key},
        ) as resp:
            resp.raise_for_status()
            items = await resp.json()

        if not items:
            embed = discord.Embed(
                title="📺 Upcoming TV Shows",
                description=f"-# No episodes scheduled in the next {days_label}.",
                color=SONARR_COLOR,
            )
            embed.set_footer(text=footer_text)
            return embed

        parsed_rows: list[tuple[bool, dt.date, float, str, int, int, str]] = []
        downloaded_count = 0

        for ep in items:
            series = discord.utils.escape_markdown((ep.get("series") or {}).get("title") or "Unknown Show")
            s = ep.get("seasonNumber") or 0
            e = ep.get("episodeNumber") or 0
            ep_title_raw = (ep.get("title") or "").strip()
            ep_title = discord.utils.escape_markdown(_truncate(ep_title_raw, 40)) if ep_title_raw else ""

            air_dt = _parse_iso_datetime(ep.get("airDateUtc"))
            air_date = _parse_date(ep.get("airDate")) or (air_dt.date() if air_dt else None)

            has_file = bool(ep.get("hasFile"))
            if has_file:
                downloaded_count += 1
            icon = "✅" if has_file else "⏳"

            parts = [f"{icon} **{series}** `S{s:02d}E{e:02d}`"]
            if ep_title:
                parts.append(f"*{ep_title}*")
            if air_dt:
                unix = int(air_dt.timestamp())
                parts.append(f"• <t:{unix}:t> (<t:{unix}:R>)")

            line = " ".join(parts)
            sort_ts = air_dt.timestamp() if air_dt else float("inf")
            parsed_rows.append((air_date is None, air_date or dt.date.max, sort_ts, series.lower(), s, e, line))

        parsed_rows.sort(key=lambda r: r[:6])
        entries = [(None if r[0] else r[1], r[6]) for r in parsed_rows]

        ep_word = "episode" if len(items) == 1 else "episodes"
        summary = f"-# {len(items)} {ep_word} scheduled"
        if downloaded_count:
            summary += f" • {downloaded_count} already downloaded"

        embed = discord.Embed(
            title="📺 Upcoming TV Shows",
            description=_compose_grouped_description(summary, entries, today),
            color=SONARR_COLOR,
        )
        embed.set_footer(text=footer_text)
        return embed

    async def _build_radarr_embed(self, today: dt.date, end_date: dt.date, days: int) -> discord.Embed:
        days_label = "1 day" if days == 1 else f"{days} days"
        footer_text = f"Radarr • Next {days_label} ({_format_short_range(today, end_date)}) • ✅ In library  ⏳ Waiting"

        if not self.radarr_url or not self.radarr_key:
            embed = discord.Embed(
                title="🎬 Upcoming Movies",
                description="-# *Radarr is not configured in `.env`.*",
                color=discord.Color.dark_grey(),
            )
            embed.set_footer(text=footer_text)
            return embed

        async with self.bot.http_session.get(
            f"{self.radarr_url}/api/v3/calendar",
            params={"start": today.isoformat(), "end": end_date.isoformat()},
            headers={"X-Api-Key": self.radarr_key},
        ) as resp:
            resp.raise_for_status()
            items = await resp.json()

        if not items:
            embed = discord.Embed(
                title="🎬 Upcoming Movies",
                description=f"-# No movies releasing in the next {days_label}.",
                color=RADARR_COLOR,
            )
            embed.set_footer(text=footer_text)
            return embed

        release_sources = (
            ("digitalRelease", "🖥️ Digital"),
            ("physicalRelease", "💿 Physical"),
            ("inCinemas", "🎟️ Theaters"),
        )

        parsed_rows: list[tuple[bool, dt.date, float, str, str]] = []
        downloaded_count = 0

        for mv in items:
            title = discord.utils.escape_markdown(mv.get("title") or "Unknown Movie")
            year = mv.get("year")
            title_label = f"**{title}** ({year})" if year else f"**{title}**"

            has_file = bool(mv.get("hasFile"))
            if has_file:
                downloaded_count += 1
            icon = "✅" if has_file else "⏳"

            all_releases: list[tuple[dt.date, dt.datetime, str]] = []
            for key, label in release_sources:
                rel_dt = _parse_iso_datetime(mv.get(key))
                if rel_dt:
                    all_releases.append((rel_dt.date(), rel_dt, label))

            in_window = [r for r in all_releases if today <= r[0] <= end_date]
            candidates = in_window or all_releases
            candidates.sort(key=lambda r: r[1])

            if candidates:
                rel_date, rel_dt, _ = candidates[0]
                same_day_labels = [label for d, _, label in candidates if d == rel_date]
                rel_badge = " / ".join(same_day_labels)
                unix = int(rel_dt.timestamp())
                line = f"{icon} {title_label} • {rel_badge} • <t:{unix}:R>"
                sort_ts = rel_dt.timestamp()
            else:
                rel_date = None
                line = f"{icon} {title_label} • Release TBA"
                sort_ts = float("inf")

            parsed_rows.append((rel_date is None, rel_date or dt.date.max, sort_ts, title.lower(), line))

        parsed_rows.sort(key=lambda r: r[:4])
        entries = [(None if r[0] else r[1], r[4]) for r in parsed_rows]

        mv_word = "movie" if len(items) == 1 else "movies"
        summary = f"-# {len(items)} {mv_word} releasing"
        if downloaded_count:
            summary += f" • {downloaded_count} already in library"

        embed = discord.Embed(
            title="🎬 Upcoming Movies",
            description=_compose_grouped_description(summary, entries, today),
            color=RADARR_COLOR,
        )
        embed.set_footer(text=footer_text)
        return embed

    @app_commands.command(name="upcoming", description="Show upcoming TV episodes and movies from Sonarr & Radarr.")
    @app_commands.describe(
        days="Number of days ahead to check (1–30)",
        category="Show both TV and movies, or filter to just one",
    )
    @app_commands.choices(
        category=[
            app_commands.Choice(name="All (TV & Movies)", value="all"),
            app_commands.Choice(name="TV Shows Only (Sonarr)", value="tv"),
            app_commands.Choice(name="Movies Only (Radarr)", value="movies"),
        ]
    )
    async def upcoming(
        self,
        interaction: discord.Interaction,
        days: app_commands.Range[int, 1, 30] = 7,
        category: app_commands.Choice[str] | None = None,
    ) -> None:
        await interaction.response.defer()
        today = dt.date.today()
        end_date = today + dt.timedelta(days=days)
        selected = category.value if category else "all"

        coros = []
        labels = []
        if selected in ("all", "tv"):
            coros.append(self._build_sonarr_embed(today, end_date, days))
            labels.append("📺 Upcoming TV Shows")
        if selected in ("all", "movies"):
            coros.append(self._build_radarr_embed(today, end_date, days))
            labels.append("🎬 Upcoming Movies")

        results = await asyncio.gather(*coros, return_exceptions=True)
        embeds: list[discord.Embed] = []
        for label, result in zip(labels, results):
            if isinstance(result, Exception):
                log.error("Failed fetching %s: %s", label, result)
                embeds.append(_error_embed(label, str(result)))
            else:
                embeds.append(result)

        await interaction.followup.send(embeds=embeds)

    async def cog_load(self) -> None:
        if self.request_channel_id:
            self.poll_seerr_requests.start()

    async def cog_unload(self) -> None:
        self.poll_seerr_requests.cancel()

    async def _fetch_arr_queue(
        self,
        base_url: str,
        api_key: str,
        include_param: str,
    ) -> list[dict]:
        if not base_url or not api_key:
            return []
        try:
            async with self.bot.http_session.get(
                f"{base_url}/api/v3/queue",
                params={include_param: "true", "pageSize": 100},
                headers={"X-Api-Key": api_key},
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    return []
                payload = await resp.json()
                records = payload.get("records")
                return records if isinstance(records, list) else []
        except Exception as exc:
            log.debug("Failed fetching queue from %s: %s", base_url, exc)
            return []

    async def _get_queue_records(
        self,
        media_type: str,
        queue_cache: dict[str, list[dict]],
    ) -> list[dict]:
        if media_type in queue_cache:
            return queue_cache[media_type]
        if media_type == "movie":
            records = await self._fetch_arr_queue(self.radarr_url, self.radarr_key, "includeMovie")
        else:
            records = await self._fetch_arr_queue(self.sonarr_url, self.sonarr_key, "includeSeries")
        queue_cache[media_type] = records
        return records

    async def _find_download_progress(
        self,
        media_type: str,
        media: dict,
        is_4k: bool,
        queue_cache: dict[str, list[dict]],
    ) -> dict | None:
        seerr_dl = _extract_seerr_download(media, is_4k)
        # Prefer Seerr's 4K tier queue info so non-4K Radarr/Sonarr downloads don't bleed in
        if is_4k and seerr_dl is not None:
            return seerr_dl

        tmdb_id = media.get("tmdbId")
        tvdb_id = media.get("tvdbId")
        records = await self._get_queue_records(media_type, queue_cache)

        matched: list[dict] = []
        if media_type == "movie" and tmdb_id:
            matched = [
                rec for rec in records if (rec.get("movie") or {}).get("tmdbId") == tmdb_id
            ]
        elif media_type == "tv" and (tvdb_id or tmdb_id):
            matched = [
                rec
                for rec in records
                if (tvdb_id and (rec.get("series") or {}).get("tvdbId") == tvdb_id)
                or (tmdb_id and (rec.get("series") or {}).get("tmdbId") == tmdb_id)
            ]

        arr_dl = _summarize_queue_items(matched)
        return arr_dl or seerr_dl

    async def _fetch_media_metadata(
        self,
        media_type: str,
        tmdb_id: int | None,
        headers: dict,
    ) -> dict:
        meta = {
            "title": f"{media_type.upper()} #{tmdb_id}" if tmdb_id else media_type.upper(),
            "year": "",
            "overview": "",
            "poster_url": None,
            "tvdb_id": None,
        }
        if not tmdb_id:
            return meta

        endpoint = "movie" if media_type == "movie" else "tv"
        try:
            async with self.bot.http_session.get(
                f"{self.seerr_url}/api/v1/{endpoint}/{tmdb_id}",
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status == 200:
                    info = await resp.json()
                    meta["title"] = info.get("title") or info.get("name") or meta["title"]
                    date = info.get("releaseDate") or info.get("firstAirDate") or ""
                    meta["year"] = f" ({date[:4]})" if len(date) >= 4 else ""
                    meta["overview"] = info.get("overview") or ""
                    if info.get("posterPath"):
                        meta["poster_url"] = f"https://image.tmdb.org/t/p/w500{info['posterPath']}"
                    external_ids = info.get("externalIds") or {}
                    if external_ids.get("tvdbId"):
                        meta["tvdb_id"] = external_ids["tvdbId"]
        except Exception as exc:
            log.debug("Failed fetching Seerr metadata for %s/%s: %s", media_type, tmdb_id, exc)
        return meta

    def _build_request_embed(
        self,
        *,
        req_id: int,
        media_type: str,
        title: str,
        year: str,
        overview: str,
        poster_url: str | None,
        requester_name: str,
        is_4k: bool,
        seasons_label: str | None,
        req_status: int,
        media_status: int,
        dl_info: dict | None,
    ) -> tuple[discord.Embed, bool, tuple]:
        # Seerr request status: 1=Pending, 2=Approved, 3=Declined, 4=Failed, 5=Completed
        # Seerr media status:   1=Unknown, 2=Pending, 3=Processing, 4=Partial, 5=Available
        dl_pct = dl_info["pct"] if dl_info else None
        dl_eta = dl_info["eta"] if dl_info else None
        dl_state = dl_info["state"] if dl_info else None

        if req_status == 3:
            stage, status_text, pct, color = "declined", "❌ Declined", 0.0, discord.Color.red()
        elif req_status == 4:
            stage, status_text, pct, color = "failed", "⚠️ Request Failed", 0.0, discord.Color.red()
        elif media_status == 5 or (req_status == 5 and media_status == 0):
            stage, status_text, pct, color = "available", "✅ Available", 100.0, discord.Color.green()
        elif dl_state == "importing":
            pct = max(97.0, min(99.0, dl_pct or 98.0))
            stage, status_text, color = "importing", f"📦 Importing ({pct:.0f}%)", discord.Color.teal()
        elif dl_info is not None and dl_pct is not None and dl_state in ("downloading", "paused", "warning"):
            pct = max(5.0, min(99.0, dl_pct))
            if dl_state == "paused":
                stage, status_text, color = "downloading", f"⏸️ Paused in Queue ({pct:.0f}%)", discord.Color.gold()
            elif dl_state == "warning":
                stage, status_text, color = "downloading", f"⚠️ Download Warning ({pct:.0f}%)", discord.Color.gold()
            else:
                stage, status_text, color = "downloading", f"📥 Downloading ({pct:.0f}%)", discord.Color.teal()
        elif media_status == 4:
            stage, status_text, pct, color = "partial", "📦 Partially Available", 85.0, discord.Color.gold()
        elif dl_state == "queued":
            stage, status_text, pct, color = "processing", "🕒 Queued in Downloader", 30.0, discord.Color.teal()
        elif media_status == 3:
            stage, status_text, pct, color = "processing", "🔎 Processing / Searching", 35.0, discord.Color.teal()
        elif req_status == 2:
            stage, status_text, pct, color = "approved", "👍 Approved", 25.0, discord.Color.blue()
        else:
            stage, status_text, pct, color = "pending", "⏳ Pending Approval", 12.0, discord.Color.orange()

        is_terminal = stage in ("available", "declined", "failed") or (
            req_status == 5 and media_status in (4, 5)
        )

        type_label = "🎬 Movie" if media_type == "movie" else "📺 TV Show"
        quality_suffix = " • 4K" if is_4k else ""
        clean_overview = _truncate(overview, 280) if overview and overview.strip() else "No synopsis available."

        embed = discord.Embed(
            title=f"{type_label} • {title}{year}{quality_suffix}",
            description=clean_overview,
            color=color,
        )
        embed.add_field(name="Status", value=status_text, inline=False)

        if stage not in ("declined", "failed"):
            bar_line = f"`{_make_progress_bar(pct)}`  `{pct:.0f}%`"
            embed.add_field(
                name="Progress",
                value=f"{_format_request_flow(stage)}\n{bar_line}",
                inline=False,
            )

        safe_requester = discord.utils.escape_markdown(requester_name)
        embed.add_field(name="Requested By", value=safe_requester, inline=True)
        embed.add_field(name="Quality", value="4K" if is_4k else "Standard", inline=True)

        if media_type == "tv" and seasons_label:
            embed.add_field(name="Seasons", value=seasons_label, inline=True)
        if dl_eta and stage == "downloading":
            embed.add_field(name="ETA", value=f"`{dl_eta}`", inline=True)

        if poster_url:
            embed.set_thumbnail(url=poster_url)

        footer_note = f"Seerr Request #{req_id}"
        if stage == "available":
            footer_note += " • Ready to watch"
        elif stage == "declined":
            footer_note += " • Declined"
        elif stage == "failed":
            footer_note += " • Failed"
        embed.set_footer(text=footer_note)
        embed.timestamp = discord.utils.utcnow()

        signature = (stage, status_text, round(pct), dl_eta, is_terminal)
        return embed, is_terminal, signature

    @tasks.loop(seconds=60)
    async def poll_seerr_requests(self) -> None:
        if not (self.seerr_url and self.seerr_key and self.request_channel_id):
            return

        headers = {"X-Api-Key": self.seerr_key, "Accept": "application/json"}
        url = f"{self.seerr_url}/api/v1/request?take=10&sort=added&sortDirection=desc"

        results: list[dict] = []
        try:
            async with self.bot.http_session.get(url, headers=headers, timeout=REQUEST_TIMEOUT) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()
                results = data.get("results") or []
        except Exception as exc:
            log.warning("Failed polling Seerr requests: %s", exc)
            return

        if results and self.last_request_id is None:
            self.last_request_id = max(r["id"] for r in results)
            return

        new_requests = (
            sorted((r for r in results if r["id"] > self.last_request_id), key=lambda r: r["id"])
            if results and self.last_request_id is not None
            else []
        )

        if not new_requests and not self.active_requests:
            return

        channel = self.bot.get_channel(self.request_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.request_channel_id)
            except Exception as exc:
                log.warning("Could not fetch Seerr request channel %s: %s", self.request_channel_id, exc)
                return

        queue_cache: dict[str, list[dict]] = {}
        posted_ids: set[int] = set()

        for req in new_requests:
            req_id = req["id"]
            try:
                await self._post_request_embed(channel, req, headers, queue_cache)
                posted_ids.add(req_id)
            except Exception:
                log.exception("Failed posting Seerr request #%s", req_id)
            self.last_request_id = req_id

        for req_id, entry in list(self.active_requests.items()):
            if req_id in posted_ids:
                continue
            try:
                await self._refresh_active_request(channel, req_id, entry, headers, queue_cache)
            except Exception:
                log.exception("Failed refreshing Seerr request #%s", req_id)

        # Keep active tracking bounded so old stalled/partial items don't grow forever
        while len(self.active_requests) > MAX_ACTIVE_REQUESTS:
            oldest_id = min(self.active_requests)
            self.active_requests.pop(oldest_id, None)

    @poll_seerr_requests.before_loop
    async def before_poll_seerr_requests(self) -> None:
        await self.bot.wait_until_ready()

    async def _post_request_embed(
        self,
        channel: discord.abc.Messageable,
        req: dict,
        headers: dict,
        queue_cache: dict[str, list[dict]],
    ) -> None:
        req_id = req["id"]
        media = dict(req.get("media") or {})
        media_type = req.get("type", "movie")
        is_4k = bool(req.get("is4k", False))
        tmdb_id = media.get("tmdbId")

        meta = await self._fetch_media_metadata(media_type, tmdb_id, headers)
        if not media.get("tvdbId") and meta.get("tvdb_id"):
            media["tvdbId"] = meta["tvdb_id"]

        requester = req.get("requestedBy") or {}
        requester_name = (
            requester.get("displayName")
            or requester.get("username")
            or requester.get("email")
            or "Unknown User"
        )
        seasons_label = _extract_season_label(req) if media_type == "tv" else None
        req_status = int(req.get("status") or 1)
        media_status = int((media.get("status4k") if is_4k else media.get("status")) or 0)

        dl_info = (
            None
            if req_status in (3, 4) or media_status == 5
            else await self._find_download_progress(media_type, media, is_4k, queue_cache)
        )

        embed, is_terminal, signature = self._build_request_embed(
            req_id=req_id,
            media_type=media_type,
            title=meta["title"],
            year=meta["year"],
            overview=meta["overview"],
            poster_url=meta["poster_url"],
            requester_name=requester_name,
            is_4k=is_4k,
            seasons_label=seasons_label,
            req_status=req_status,
            media_status=media_status,
            dl_info=dl_info,
        )

        sent = await channel.send(embed=embed)
        if not is_terminal:
            self.active_requests[req_id] = {
                "message_id": sent.id,
                "channel_id": sent.channel.id,
                "media_type": media_type,
                "tmdb_id": tmdb_id,
                "tvdb_id": media.get("tvdbId"),
                "title": meta["title"],
                "year": meta["year"],
                "overview": meta["overview"],
                "poster_url": meta["poster_url"],
                "requester_name": requester_name,
                "is_4k": is_4k,
                "seasons_label": seasons_label,
                "signature": signature,
            }

    async def _refresh_active_request(
        self,
        fallback_channel: discord.abc.Messageable,
        req_id: int,
        entry: dict,
        headers: dict,
        queue_cache: dict[str, list[dict]],
    ) -> None:
        async with self.bot.http_session.get(
            f"{self.seerr_url}/api/v1/request/{req_id}",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            if resp.status == 404:
                self.active_requests.pop(req_id, None)
                return
            if resp.status != 200:
                return
            req = await resp.json()

        media = dict(req.get("media") or {})
        if not media.get("tmdbId") and entry.get("tmdb_id"):
            media["tmdbId"] = entry["tmdb_id"]
        if not media.get("tvdbId") and entry.get("tvdb_id"):
            media["tvdbId"] = entry["tvdb_id"]
        elif media.get("tvdbId") and not entry.get("tvdb_id"):
            entry["tvdb_id"] = media["tvdbId"]

        media_type = entry["media_type"]
        is_4k = entry["is_4k"]
        req_status = int(req.get("status") or 1)
        media_status = int((media.get("status4k") if is_4k else media.get("status")) or 0)

        dl_info = (
            None
            if req_status in (3, 4) or media_status == 5
            else await self._find_download_progress(media_type, media, is_4k, queue_cache)
        )

        embed, is_terminal, signature = self._build_request_embed(
            req_id=req_id,
            media_type=media_type,
            title=entry["title"],
            year=entry["year"],
            overview=entry["overview"],
            poster_url=entry["poster_url"],
            requester_name=entry["requester_name"],
            is_4k=is_4k,
            seasons_label=entry["seasons_label"],
            req_status=req_status,
            media_status=media_status,
            dl_info=dl_info,
        )

        if signature == entry.get("signature"):
            if is_terminal:
                self.active_requests.pop(req_id, None)
            return

        target_channel = fallback_channel
        entry_channel_id = entry.get("channel_id")
        if entry_channel_id and getattr(fallback_channel, "id", None) != entry_channel_id:
            target_channel = self.bot.get_channel(entry_channel_id) or fallback_channel

        try:
            if hasattr(target_channel, "get_partial_message"):
                await target_channel.get_partial_message(entry["message_id"]).edit(embed=embed)
            else:
                msg = await target_channel.fetch_message(entry["message_id"])
                await msg.edit(embed=embed)
        except discord.NotFound:
            self.active_requests.pop(req_id, None)
            return
        except discord.HTTPException as exc:
            log.warning("Failed editing Seerr request embed #%s: %s", req_id, exc)
            return

        entry["signature"] = signature
        if is_terminal:
            self.active_requests.pop(req_id, None)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MediaCog(bot))