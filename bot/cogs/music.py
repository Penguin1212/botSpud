import asyncio
import logging
import os
import random
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlparse

import discord
from discord import app_commands
from discord.ext import commands, tasks
import yt_dlp

from bot.config_store import get_setting
from bot.playlist_store import (
    create_playlist_from_recap,
    get_session_recap,
    init_playlist_db,
    list_session_recaps,
    save_session_recap,
)

log = logging.getLogger("mediabot.music")

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

PROGRESS_INTERVAL_SECONDS = 5.0
MAX_QUEUE_DISPLAY_IN_CARD = 10
MAX_HISTORY_SIZE = 25
BUMP_DEBOUNCE_SECONDS = 2.0
MIN_BUMP_COOLDOWN_SECONDS = 4.0
MAX_RECAP_CHARS = 3500
MAX_PLAYLIST_FETCH = 2500

LOOP_CYCLE = ("off", "queue", "track")
LOOP_LABELS = {
    "off": ("Loop: Off", "🔁", discord.ButtonStyle.secondary),
    "queue": ("Loop: Queue", "🔁", discord.ButtonStyle.success),
    "track": ("Loop: Track", "🔂", discord.ButtonStyle.primary),
}

_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}


def _is_ephemeral() -> bool:
    return bool(get_setting("ephemeral_responses", True))


def _build_ydl_opts() -> dict:
    opts: dict = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch",
        "source_address": "0.0.0.0",
    }
    cookies = os.getenv("YTDLP_COOKIES_FILE", "").strip()
    if cookies and os.path.isfile(cookies):
        opts["cookiefile"] = cookies
    return opts


def resolve_track_info(query: str) -> dict:
    with yt_dlp.YoutubeDL(_build_ydl_opts()) as ydl:
        info = ydl.extract_info(query, download=False)
        if "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise ValueError("No results found.")
            info = entries[0]
        return info


@dataclass(frozen=True)
class YouTubeLinkInfo:
    raw: str
    is_playlist: bool = False
    is_mix: bool = False
    video_id: str | None = None
    list_id: str | None = None
    video_url: str | None = None
    playlist_url: str | None = None


def inspect_youtube_url(raw: str) -> YouTubeLinkInfo:
    candidate = raw.strip()
    if not candidate:
        return YouTubeLinkInfo(raw=raw)

    parsed = urlparse(candidate)
    if not parsed.scheme and candidate.lower().startswith(
        tuple(f"{host}/" for host in _YOUTUBE_HOSTS)
    ):
        parsed = urlparse(f"https://{candidate}")

    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in _YOUTUBE_HOSTS:
        return YouTubeLinkInfo(raw=raw)

    qs = parse_qs(parsed.query)
    path_parts = [p for p in parsed.path.split("/") if p]

    video_id: str | None = None
    if host == "youtu.be":
        if path_parts:
            video_id = path_parts[0]
    else:
        raw_v = (qs.get("v") or [None])[0]
        if raw_v:
            video_id = raw_v.strip()
        elif (
            len(path_parts) >= 2
            and path_parts[0] in ("shorts", "live", "embed")
            and path_parts[1] != "videoseries"
        ):
            video_id = path_parts[1].strip()

    raw_list = (qs.get("list") or [None])[0]
    list_id = raw_list.strip() if raw_list and raw_list.strip() else None

    video_url = (
        f"https://www.youtube.com/watch?{urlencode({'v': video_id})}"
        if video_id
        else None
    )
    playlist_url = (
        f"https://www.youtube.com/playlist?{urlencode({'list': list_id})}"
        if list_id
        else None
    )

    if list_id:
        # Auto-generated radio mixes start with RD (RDCLAK... are finite curated playlists)
        is_mix = list_id.startswith("RD") and not list_id.startswith("RDCLAK")
        return YouTubeLinkInfo(
            raw=raw,
            is_playlist=not is_mix,
            is_mix=is_mix,
            video_id=video_id,
            list_id=list_id,
            video_url=video_url,
            playlist_url=playlist_url,
        )

    return YouTubeLinkInfo(
        raw=raw,
        is_playlist=False,
        is_mix=False,
        video_id=video_id,
        video_url=video_url,
    )


def _pick_thumbnail(entry: dict) -> str | None:
    thumb = entry.get("thumbnail")
    if isinstance(thumb, str) and thumb:
        return thumb
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        last = thumbs[-1]
        if isinstance(last, dict) and isinstance(last.get("url"), str):
            return last["url"]
    return None


def _extract_entry_video_url(entry: dict) -> str | None:
    raw_url = entry.get("url")
    video_id = entry.get("id")
    if isinstance(raw_url, str) and raw_url.startswith(("http://", "https://")):
        cleaned = inspect_youtube_url(raw_url)
        return cleaned.video_url or raw_url
    if isinstance(video_id, str) and video_id:
        return f"https://www.youtube.com/watch?{urlencode({'v': video_id})}"
    if isinstance(raw_url, str) and raw_url:
        return f"https://www.youtube.com/watch?{urlencode({'v': raw_url})}"
    return None


def resolve_first_playlist_track(playlist_url: str) -> dict:
    opts = _build_ydl_opts()
    opts.update(
        {
            "noplaylist": False,
            "extract_flat": "in_playlist",
            "ignoreerrors": True,
            "playlistend": 10,
        }
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(playlist_url, download=False)
    if not info:
        raise ValueError("Could not load that playlist (it may be private or deleted).")

    for entry in info.get("entries") or []:
        if not entry:
            continue
        title = entry.get("title") or ""
        if title in ("[Private video]", "[Deleted video]"):
            continue
        video_url = _extract_entry_video_url(entry)
        if video_url:
            return resolve_track_info(video_url)

    raise ValueError("No playable videos were found in that playlist.")


def resolve_playlist_entries(
    playlist_url: str,
    *,
    requested_by: str,
    max_fetch: int = MAX_PLAYLIST_FETCH,
) -> tuple[list["Track"], int, bool]:
    """Fetches flat metadata for a YouTube playlist.
    Returns (tracks, unavailable_count, truncated)."""
    opts = _build_ydl_opts()
    opts.update(
        {
            "noplaylist": False,
            "extract_flat": "in_playlist",
            "ignoreerrors": True,
            "playlistend": max_fetch + 1,  # +1 probe detects truncation reliably
        }
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(playlist_url, download=False)
    if not info:
        raise ValueError("Could not load that playlist (it may be private or deleted).")

    raw_entries = list(info.get("entries") or [])
    truncated = len(raw_entries) > max_fetch
    tracks: list[Track] = []
    unavailable = 0

    for entry in raw_entries[:max_fetch]:
        if not entry:
            unavailable += 1
            continue
        title = entry.get("title") or ""
        if title in ("[Private video]", "[Deleted video]"):
            unavailable += 1
            continue
        video_url = _extract_entry_video_url(entry)
        if not video_url:
            unavailable += 1
            continue
        raw_dur = entry.get("duration")
        duration = (
            None
            if entry.get("is_live")
            else (
                int(raw_dur)
                if isinstance(raw_dur, (int, float)) and raw_dur > 0
                else None
            )
        )
        tracks.append(
            Track(
                title=title or "Unknown title",
                webpage_url=video_url,
                requested_by=requested_by,
                duration=duration,
                thumbnail=_pick_thumbnail(entry),
            )
        )

    return tracks, unavailable, truncated


class _PlaylistChoiceButton(discord.ui.Button):
    def __init__(
        self,
        *,
        choice_value: str,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label, emoji=emoji, style=style)
        self.choice_value = choice_value

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, YouTubePlaylistChoiceView) or view.choice is not None:
            return
        view.choice = self.choice_value
        view.disable_all()
        loading = (
            "⏳ Loading playlist…"
            if self.choice_value == "playlist"
            else "⏳ Loading song…"
        )
        await interaction.response.edit_message(content=loading, view=view)
        view.stop()


class YouTubePlaylistChoiceView(discord.ui.View):
    def __init__(
        self,
        *,
        author_id: int,
        has_single_video: bool,
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.choice: str | None = None

        single_label = "Just This Song" if has_single_video else "First Song Only"
        self.add_item(
            _PlaylistChoiceButton(
                choice_value="playlist",
                label="Whole Playlist",
                emoji="📋",
                style=discord.ButtonStyle.primary,
            )
        )
        self.add_item(
            _PlaylistChoiceButton(
                choice_value="single",
                label=single_label,
                emoji="🎵",
                style=discord.ButtonStyle.secondary,
            )
        )

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran this command can choose.",
                ephemeral=_is_ephemeral(),
            )
            return False
        return True


def format_time(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_duration_words(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _build_progress_bar(elapsed: float, duration: int | None, length: int = 18) -> str:
    if not duration or duration <= 0:
        return f"🔴 **LIVE**  •  `{format_time(elapsed)}`"
    clamped = max(0.0, min(elapsed, float(duration)))
    filled = int(round((clamped / float(duration)) * length))
    bar = "▓" * filled + "░" * (length - filled)
    return f"`{bar}`  `{format_time(clamped)} / {format_time(duration)}`"


def safe_label(text: str, max_len: int = 75) -> str:
    cleaned = text.replace("\r", " ").replace("\n", " ").replace("[", "(").replace("]", ")")
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def safe_name(name: str, max_len: int = 32) -> str:
    return discord.utils.escape_markdown(name.replace("\n", " "))[:max_len]


def _status_badge(status: str) -> str:
    return {
        "played": "✅ Full",
        "skipped": "⏭️ Skipped",
        "went_back": "⏪ Back",
        "stopped": "⏹️ Stopped",
        "failed": "⚠️ Failed",
    }.get(status, "• Played")


@dataclass
class Track:
    title: str
    webpage_url: str
    requested_by: str
    duration: int | None = None
    thumbnail: str | None = None


@dataclass
class PlaybackState:
    started_at: float | None = None
    elapsed_before_pause: float = 0.0
    paused: bool = False

    def elapsed_seconds(self) -> float:
        total = self.elapsed_before_pause
        if not self.paused and self.started_at is not None:
            total += max(0.0, time.monotonic() - self.started_at)
        return total


@dataclass
class SessionTrackRecord:
    title: str
    webpage_url: str
    requested_by: str
    duration: int | None
    thumbnail: str | None
    status: str = "playing"
    played_seconds: float = 0.0

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "webpage_url": self.webpage_url,
            "requested_by": self.requested_by,
            "duration": self.duration,
            "thumbnail": self.thumbnail,
            "status": self.status,
            "played_seconds": round(self.played_seconds, 1),
        }


@dataclass
class MusicSession:
    started_at_wall: datetime
    started_at_mono: float
    voice_channel_name: str = "Voice Channel"
    tracks: list[SessionTrackRecord] = field(default_factory=list)
    listeners: dict[int, str] = field(default_factory=dict)
    total_play_seconds: float = 0.0
    current_record: SessionTrackRecord | None = None


class _ControlButton(discord.ui.Button):
    def __init__(
        self,
        *,
        action: str,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label, emoji=emoji, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if isinstance(view, NowPlayingView):
            await view.handle_action(interaction, self.action)


HISTORY_PAGE_SIZE = 10
MAX_RECAP_SCAN = 100


def _format_history_time(raw: str | int | float | None) -> str:
    if not raw:
        return "current session"
    if isinstance(raw, (int, float)):
        return f"<t:{int(raw)}:R>"
    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return f"<t:{int(dt.timestamp())}:R>"
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return f"<t:{int(dt.timestamp())}:R>"
    except ValueError:
        return safe_label(raw, 24)


class _HistoryPageView(discord.ui.View):
    def __init__(
        self,
        *,
        entries: list[dict],
        total_matches: int,
        search: str | None,
    ) -> None:
        super().__init__(timeout=120.0)
        self.entries = entries
        self.total_matches = total_matches
        self.search = search
        self.max_page = max(0, (len(entries) - 1) // HISTORY_PAGE_SIZE)
        self.page = 0
        self.message: discord.Message | None = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.max_page

    def build_embed(self) -> discord.Embed:
        start = self.page * HISTORY_PAGE_SIZE
        page_entries = self.entries[start : start + HISTORY_PAGE_SIZE]
        lines: list[str] = []
        for idx, entry in enumerate(page_entries, start=start + 1):
            badge = (
                "🎵 Playing"
                if entry["status"] == "playing"
                else _status_badge(entry["status"])
            )
            title_safe = safe_label(entry["title"] or "Unknown title", 58)
            url = entry["webpage_url"] or ""
            title_md = (
                f"[{title_safe}]({url})"
                if url.startswith(("http://", "https://"))
                else title_safe
            )
            dur = f" `[{format_time(entry['duration'])}]`" if entry["duration"] else ""
            requester = safe_name(entry["requested_by"] or "Unknown", 24)
            when = _format_history_time(entry["timestamp"])
            lines.append(
                f"{idx}. {badge} — **{title_md}**{dur} • {requester} • {when}"
            )

        title = "🕘 Song History"
        if self.search:
            title += f" (matching “{safe_label(self.search, 30)}”)"

        embed = discord.Embed(
            title=title,
            description="\n".join(lines)[:4000] if lines else "*No songs recorded yet.*",
            color=discord.Color.blurple(),
        )
        footer = (
            f"Showing latest {len(self.entries)} of {self.total_matches} matching song(s)"
            if self.total_matches > len(self.entries)
            else f"{len(self.entries)} song(s)"
        )
        if self.max_page > 0:
            footer += f" • Page {self.page + 1}/{self.max_page + 1}"
        footer += " • Saved times reflect session end"
        embed.set_footer(text=footer)
        return embed

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.secondary, emoji="◀️")
    async def prev_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, emoji="▶️")
    async def next_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = min(self.max_page, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class NowPlayingView(discord.ui.LayoutView):
    def __init__(
        self,
        cog: "MusicCog",
        guild_id: int,
        track: Track | None,
        state: PlaybackState | None,
        queue: list[Track],
        has_history: bool,
        loop_mode: str = "off",
        status_override: str | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id

        is_paused = bool(state and state.paused)
        controls_active = track is not None

        if not controls_active:
            accent = discord.Color.dark_grey()
        elif is_paused:
            accent = discord.Color.gold()
        else:
            accent = discord.Color.blurple()

        container = discord.ui.Container(accent_color=accent)

        if track is not None and state is not None:
            status_text = "⏸️ Paused" if is_paused else "🎵 Now Playing"
            title_safe = safe_label(track.title, 75)
            title_md = (
                f"[{title_safe}]({track.webpage_url})"
                if track.webpage_url.startswith(("http://", "https://"))
                else title_safe
            )
            loop_badge = ""
            if loop_mode == "queue":
                loop_badge = " • 🔁 Looping queue"
            elif loop_mode == "track":
                loop_badge = " • 🔂 Looping track"

            header_md = (
                f"### {status_text}\n"
                f"**{title_md}**\n"
                f"-# Requested by {safe_name(track.requested_by)}{loop_badge}"
            )
            if (
                track.thumbnail
                and track.thumbnail.startswith(("http://", "https://"))
                and len(track.thumbnail) <= 2048
            ):
                container.add_item(
                    discord.ui.Section(
                        discord.ui.TextDisplay(header_md),
                        accessory=discord.ui.Thumbnail(track.thumbnail),
                    )
                )
            else:
                container.add_item(discord.ui.TextDisplay(header_md))

            container.add_item(
                discord.ui.TextDisplay(
                    _build_progress_bar(state.elapsed_seconds(), track.duration)
                )
            )
        else:
            container.add_item(
                discord.ui.TextDisplay(f"### {status_override or '⏹️ Nothing Playing'}")
            )

        row = discord.ui.ActionRow()
        row.add_item(
            _ControlButton(
                action="back",
                label="Back",
                emoji="⏮️",
                style=discord.ButtonStyle.secondary,
                disabled=not (controls_active and has_history),
            )
        )
        row.add_item(
            _ControlButton(
                action="play_pause",
                label="Play" if is_paused else "Pause",
                emoji="▶️" if is_paused else "⏸️",
                style=discord.ButtonStyle.success if is_paused else discord.ButtonStyle.primary,
                disabled=not controls_active,
            )
        )
        row.add_item(
            _ControlButton(
                action="stop",
                label="Stop",
                emoji="⏹️",
                style=discord.ButtonStyle.danger,
                disabled=not controls_active,
            )
        )
        row.add_item(
            _ControlButton(
                action="skip",
                label="Skip",
                emoji="⏭️",
                style=discord.ButtonStyle.secondary,
                disabled=not controls_active,
            )
        )
        container.add_item(row)

        loop_label, loop_emoji, loop_style = LOOP_LABELS.get(
            loop_mode, LOOP_LABELS["off"]
        )
        row2 = discord.ui.ActionRow()
        row2.add_item(
            _ControlButton(
                action="loop",
                label=loop_label,
                emoji=loop_emoji,
                style=loop_style,
                disabled=not controls_active,
            )
        )
        row2.add_item(
            _ControlButton(
                action="shuffle",
                label="Shuffle",
                emoji="🔀",
                style=discord.ButtonStyle.secondary,
                disabled=not (controls_active and len(queue) >= 2),
            )
        )
        container.add_item(row2)

        container.add_item(
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small, visible=True)
        )
        if queue:
            lines = [f"**Up Next ({len(queue)})**"]
            for idx, item in enumerate(queue[:MAX_QUEUE_DISPLAY_IN_CARD], start=1):
                dur = f" `[{format_time(item.duration)}]`" if item.duration else ""
                lines.append(
                    f"{idx}. **{safe_label(item.title, 60)}**{dur} — {safe_name(item.requested_by)}"
                )
            remaining = len(queue) - MAX_QUEUE_DISPLAY_IN_CARD
            if remaining > 0:
                lines.append(f"-# …and {remaining} more in queue (use `/queue` for more)")
            queue_md = "\n".join(lines)
            if len(queue_md) > 2500:
                queue_md = queue_md[:2490].rstrip() + "\n-# …"
        else:
            queue_md = "**Up Next**\n-# No songs queued — use `/play` to add more."

        container.add_item(discord.ui.TextDisplay(queue_md))
        self.add_item(container)

    async def handle_action(self, interaction: discord.Interaction, action: str) -> None:
        await self.cog.handle_player_button(interaction, action)


class _RecapActionButton(discord.ui.Button):
    def __init__(
        self,
        *,
        custom_id: str,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(
            custom_id=custom_id,
            label=label,
            emoji=emoji,
            style=style,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        # Handled exclusively in MusicCog.on_interaction so clicks survive restarts
        # without double-responding while the view is still in memory.
        return


class SessionRecapView(discord.ui.LayoutView):
    def __init__(
        self,
        *,
        text_blocks: list[str],
        recap_id: int | None = None,
        saveable_count: int = 0,
        played_count: int = 0,
        show_save_controls: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_color=discord.Color.teal())

        for idx, block in enumerate(text_blocks):
            if idx > 0:
                container.add_item(
                    discord.ui.Separator(spacing=discord.SeparatorSpacing.small, visible=True)
                )
            container.add_item(discord.ui.TextDisplay(block))

        if show_save_controls and recap_id is not None:
            container.add_item(
                discord.ui.Separator(spacing=discord.SeparatorSpacing.small, visible=True)
            )
            container.add_item(
                discord.ui.TextDisplay(
                    "**Save This Session as a Playlist**\n"
                    "-# Click a button below to save right away, or manage saved lists with `/playlist`."
                )
            )
            row = discord.ui.ActionRow()
            row.add_item(
                _RecapActionButton(
                    custom_id=f"recap_save:all:{recap_id}",
                    label=f"Save All ({saveable_count})",
                    emoji="💾",
                    style=discord.ButtonStyle.primary,
                    disabled=saveable_count == 0,
                )
            )
            row.add_item(
                _RecapActionButton(
                    custom_id=f"recap_save:played:{recap_id}",
                    label=f"Fully Played ({played_count})",
                    emoji="✅",
                    style=discord.ButtonStyle.success,
                    disabled=played_count == 0,
                )
            )
            container.add_item(row)

        self.add_item(container)


class SaveSessionModal(discord.ui.Modal):
    def __init__(
        self,
        recap_id: int,
        mode: str,
        default_name: str,
        track_count: int,
    ) -> None:
        label = "Fully Played" if mode == "played" else "All Songs"
        super().__init__(title=f"Save {label} ({track_count})")
        self.recap_id = recap_id
        self.mode = mode
        self.name_input = discord.ui.TextInput(
            default=default_name[:50],
            min_length=1,
            max_length=50,
            placeholder="e.g. Friday Night Mix",
            required=True,
        )
        self.add_item(
            discord.ui.Label(text="Playlist name", component=self.name_input)
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use this inside a server.", ephemeral=_is_ephemeral()
            )
            return

        playlist_name = self.name_input.value.strip()
        try:
            playlist, count = create_playlist_from_recap(
                interaction.guild.id,
                self.recap_id,
                name=playlist_name,
                mode=self.mode,
                owner_id=interaction.user.id,
                owner_name=interaction.user.display_name,
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=_is_ephemeral())
            return

        await interaction.response.send_message(
            f"Saved playlist **{playlist['name']}** with **{count}** song(s).\n"
            f"Play it anytime with `/playlist play name:{playlist['name']}` or inspect it with `/playlist view name:{playlist['name']}`.",
            ephemeral=_is_ephemeral(),
        )


def _chunk_lines(lines: list[str], first_budget: int, next_budget: int) -> list[list[str]]:
    if not lines:
        return [[]]
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    budget = first_budget

    for line in lines:
        line_len = len(line) + 1
        if current and current_len + line_len > budget:
            chunks.append(current)
            current = [line]
            current_len = line_len
            budget = next_budget
        else:
            current.append(line)
            current_len += line_len

    if current:
        chunks.append(current)
    return chunks


class MusicCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.queues: dict[int, deque[Track]] = {}
        self.history: dict[int, deque[Track]] = {}
        self.now_playing: dict[int, Track | None] = {}
        self.playback_states: dict[int, PlaybackState] = {}
        self.sessions: dict[int, MusicSession] = {}
        self.player_messages: dict[int, discord.Message] = {}
        self.text_channels: dict[int, discord.abc.Messageable] = {}
        self.idle_tasks: dict[int, asyncio.Task[None]] = {}
        self._bump_tasks: dict[int, asyncio.Task[None]] = {}
        self._play_tokens: dict[int, int] = {}
        self._edit_locks: dict[int, asyncio.Lock] = {}
        self._last_bump_at: dict[int, float] = {}
        self._reposting_guilds: set[int] = set()
        self._stopping_guilds: set[int] = set()
        self.loop_modes: dict[int, str] = {}

    async def cog_load(self) -> None:
        init_playlist_db()
        self._progress_loop.start()

    async def cog_unload(self) -> None:
        self._progress_loop.cancel()
        for task in list(self.idle_tasks.values()):
            if not task.done():
                task.cancel()
        self.idle_tasks.clear()
        for task in list(self._bump_tasks.values()):
            if not task.done():
                task.cancel()
        self._bump_tasks.clear()

    def _get_queue(self, guild_id: int) -> deque[Track]:
        return self.queues.setdefault(guild_id, deque())

    def _get_history(self, guild_id: int) -> deque[Track]:
        return self.history.setdefault(guild_id, deque(maxlen=MAX_HISTORY_SIZE))

    def _get_edit_lock(self, guild_id: int) -> asyncio.Lock:
        return self._edit_locks.setdefault(guild_id, asyncio.Lock())

    def _bump_token(self, guild_id: int) -> int:
        token = self._play_tokens.get(guild_id, 0) + 1
        self._play_tokens[guild_id] = token
        return token

    def _cancel_idle_timer(self, guild_id: int) -> None:
        task = self.idle_tasks.pop(guild_id, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _cancel_bump_task(self, guild_id: int) -> None:
        task = self._bump_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    def _ensure_session(self, guild: discord.Guild, vc: discord.VoiceClient) -> MusicSession:
        session = self.sessions.get(guild.id)
        if session is None:
            vc_name = vc.channel.name if vc.channel else "Voice Channel"
            session = MusicSession(
                started_at_wall=datetime.now(timezone.utc),
                started_at_mono=time.monotonic(),
                voice_channel_name=vc_name,
            )
            self.sessions[guild.id] = session
        elif vc.channel:
            session.voice_channel_name = vc.channel.name
        self._record_listeners(guild, vc)
        return session

    def _record_listeners(self, guild: discord.Guild, vc: discord.VoiceClient) -> None:
        session = self.sessions.get(guild.id)
        if not session or not vc.channel:
            return
        for member in vc.channel.members:
            if not member.bot:
                session.listeners[member.id] = member.display_name

    def _finalize_current_track(self, guild_id: int, status: str) -> None:
        session = self.sessions.get(guild_id)
        if not session or session.current_record is None:
            return
        state = self.playback_states.get(guild_id)
        elapsed = state.elapsed_seconds() if state else 0.0
        record = session.current_record
        if record.duration and elapsed > record.duration:
            elapsed = float(record.duration)
        record.played_seconds = max(0.0, elapsed)
        record.status = status
        session.total_play_seconds += record.played_seconds
        session.current_record = None

    def _build_player_view(
        self,
        guild: discord.Guild,
        *,
        status_override: str | None = None,
    ) -> NowPlayingView:
        return NowPlayingView(
            cog=self,
            guild_id=guild.id,
            track=self.now_playing.get(guild.id),
            state=self.playback_states.get(guild.id),
            queue=list(self._get_queue(guild.id)),
            has_history=bool(self._get_history(guild.id)),
            loop_mode=self.loop_modes.get(guild.id, "off"),
            status_override=status_override,
        )

    def _is_message_at_bottom(self, msg: discord.Message) -> bool:
        last_id = getattr(msg.channel, "last_message_id", None)
        if last_id is None:
            return True
        return last_id == msg.id

    async def _update_player_message(
        self,
        guild: discord.Guild,
        *,
        text_channel: discord.abc.Messageable | None = None,
        status_override: str | None = None,
        bump_if_buried: bool = False,
        ignore_cooldown: bool = False,
    ) -> None:
        async with self._get_edit_lock(guild.id):
            view = self._build_player_view(guild, status_override=status_override)
            msg = self.player_messages.get(guild.id)
            target_channel = (
                text_channel
                or self.text_channels.get(guild.id)
                or (msg.channel if msg else None)
            )

            should_repost = False
            if (
                msg is not None
                and bump_if_buried
                and target_channel is not None
                and bool(get_setting("keep_player_at_bottom", True))
            ):
                if not self._is_message_at_bottom(msg):
                    elapsed_since = time.monotonic() - self._last_bump_at.get(guild.id, 0.0)
                    if ignore_cooldown or elapsed_since >= MIN_BUMP_COOLDOWN_SECONDS:
                        should_repost = True

            if should_repost and msg is not None and target_channel is not None:
                self._reposting_guilds.add(guild.id)
                try:
                    sent = await target_channel.send(
                        view=view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    self.player_messages[guild.id] = sent
                    self._last_bump_at[guild.id] = time.monotonic()
                    try:
                        await msg.delete()
                    except discord.HTTPException:
                        pass
                    return
                except discord.HTTPException as exc:
                    log.warning("Failed to repost player message in guild %s: %s", guild.id, exc)
                finally:
                    self._reposting_guilds.discard(guild.id)

            if msg is not None:
                try:
                    await msg.edit(
                        view=view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                except discord.NotFound:
                    self.player_messages.pop(guild.id, None)
                    msg = None
                except discord.HTTPException as exc:
                    log.warning("Failed to update player message in guild %s: %s", guild.id, exc)
                    return

            if msg is None and target_channel is not None and (
                self.now_playing.get(guild.id) is not None or self.sessions.get(guild.id) is not None
            ):
                self._reposting_guilds.add(guild.id)
                try:
                    sent = await target_channel.send(
                        view=view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    self.player_messages[guild.id] = sent
                    self._last_bump_at[guild.id] = time.monotonic()
                except discord.HTTPException as exc:
                    log.warning("Failed to send player message in guild %s: %s", guild.id, exc)
                finally:
                    self._reposting_guilds.discard(guild.id)

    def _schedule_bump(self, guild: discord.Guild) -> None:
        existing = self._bump_tasks.get(guild.id)
        if existing and not existing.done():
            return

        async def _debounced() -> None:
            try:
                since = time.monotonic() - self._last_bump_at.get(guild.id, 0.0)
                wait_for = max(BUMP_DEBOUNCE_SECONDS, MIN_BUMP_COOLDOWN_SECONDS - since)
                await asyncio.sleep(wait_for)
                if not get_setting("keep_player_at_bottom", True):
                    return
                if self.sessions.get(guild.id) is None:
                    return
                msg = self.player_messages.get(guild.id)
                if msg is None or self._is_message_at_bottom(msg):
                    return
                await self._update_player_message(
                    guild,
                    bump_if_buried=True,
                    ignore_cooldown=True,
                )
            except asyncio.CancelledError:
                pass
            finally:
                self._bump_tasks.pop(guild.id, None)

        self._bump_tasks[guild.id] = self.bot.loop.create_task(_debounced())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild:
            return
        if not get_setting("keep_player_at_bottom", True):
            return
        guild_id = message.guild.id
        if guild_id in self._reposting_guilds:
            return
        if self.sessions.get(guild_id) is None:
            return
        msg = self.player_messages.get(guild_id)
        if msg is None or message.channel.id != msg.channel.id or message.id == msg.id:
            return
        if self.bot.user and message.author.id == self.bot.user.id:
            if (time.monotonic() - self._last_bump_at.get(guild_id, 0.0)) < 3.0:
                return
        self._schedule_bump(message.guild)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component or not interaction.guild:
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id", ""))
        if not custom_id.startswith("recap_save:"):
            return

        parts = custom_id.split(":", 2)
        if len(parts) != 3:
            return
        _, mode, raw_id = parts
        if mode not in ("all", "played") or not raw_id.isdigit():
            return

        recap = get_session_recap(int(raw_id))
        if not recap or recap["guild_id"] != interaction.guild.id:
            await interaction.response.send_message(
                "That session recap is no longer available.", ephemeral=_is_ephemeral()
            )
            return

        tracks = recap["tracks"]
        if mode == "played":
            count = sum(1 for t in tracks if t.get("status") == "played")
        else:
            count = sum(1 for t in tracks if t.get("status") != "failed")

        if count == 0:
            await interaction.response.send_message(
                "No matching songs from that session can be saved.", ephemeral=_is_ephemeral()
            )
            return

        now_local = datetime.now()
        default_name = f"Session {now_local.strftime('%b')} {now_local.day}"
        await interaction.response.send_modal(
            SaveSessionModal(int(raw_id), mode, default_name, count)
        )

    @tasks.loop(seconds=PROGRESS_INTERVAL_SECONDS)
    async def _progress_loop(self) -> None:
        for guild_id in list(self.player_messages.keys()):
            guild = self.bot.get_guild(guild_id)
            if not guild:
                self.player_messages.pop(guild_id, None)
                continue
            vc = guild.voice_client
            state = self.playback_states.get(guild_id)
            current = self.now_playing.get(guild_id)
            if (
                not isinstance(vc, discord.VoiceClient)
                or not vc.is_connected()
                or not current
                or not state
                or state.paused
                or not vc.is_playing()
            ):
                continue
            await self._update_player_message(guild)

    @_progress_loop.before_loop
    async def _before_progress_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _publish_session_recap(
        self,
        guild: discord.Guild,
        text_channel: discord.abc.Messageable | None,
        *,
        end_reason: str,
        edit_interaction: discord.Interaction | None = None,
    ) -> None:
        self._cancel_bump_task(guild.id)
        session = self.sessions.pop(guild.id, None)

        async with self._get_edit_lock(guild.id):
            msg = self.player_messages.pop(guild.id, None)
            target_channel = (
                text_channel
                or self.text_channels.pop(guild.id, None)
                or (msg.channel if msg else None)
            )
            if target_channel is not None and guild.id in self.text_channels:
                self.text_channels.pop(guild.id, None)

            if not session or not session.tracks:
                fallback_view = SessionRecapView(
                    text_blocks=[f"### ⏹️ Session Ended\n-# {end_reason}"],
                    show_save_controls=False,
                )
                await self._deliver_recap_views(
                    guild,
                    [fallback_view],
                    msg=msg,
                    target_channel=target_channel,
                    edit_interaction=edit_interaction,
                )
                return

            recap_id = save_session_recap(guild.id, [t.to_dict() for t in session.tracks])
            played_count = sum(1 for t in session.tracks if t.status == "played")
            skipped_count = sum(1 for t in session.tracks if t.status == "skipped")
            saveable_count = sum(1 for t in session.tracks if t.status != "failed")
            session_span = max(0.0, time.monotonic() - session.started_at_mono)

            req_counts = Counter(
                t.requested_by for t in session.tracks if t.status != "failed"
            )
            top_requesters = ", ".join(
                f"{safe_name(name, 24)} ({cnt})" for name, cnt in req_counts.most_common(5)
            ) or "None"

            listener_names = [safe_name(n, 24) for n in session.listeners.values()]
            if listener_names:
                listeners_str = ", ".join(listener_names[:15])
                if len(listener_names) > 15:
                    listeners_str += f" …+{len(listener_names) - 15} more"
            else:
                listeners_str = "None recorded"
            if len(listeners_str) > 350:
                listeners_str = listeners_str[:345].rstrip() + "…"

            header_md = f"### 🎧 Music Session Recap\n-# {end_reason}"
            stats_md = (
                f"**Time Playing Music:** `{format_duration_words(session.total_play_seconds)}`\n"
                f"**Session Span:** `{format_duration_words(session_span)}`  •  "
                f"**Voice Channel:** `#{safe_name(session.voice_channel_name, 30)}`\n"
                f"**Tracks:** `{len(session.tracks)}` total "
                f"(`{played_count}` full, `{skipped_count}` skipped)\n"
                f"**Listeners ({len(listener_names)}):** {listeners_str}\n"
                f"**Requested Most:** {top_requesters}"
            )

            track_lines: list[str] = []
            for idx, rec in enumerate(session.tracks, start=1):
                badge = _status_badge(rec.status)
                title_safe = safe_label(rec.title, 58)
                title_md = (
                    f"[{title_safe}]({rec.webpage_url})"
                    if rec.webpage_url.startswith(("http://", "https://"))
                    else title_safe
                )
                if rec.status == "played":
                    dur_str = f" `[{format_time(rec.duration)}]`" if rec.duration else ""
                elif rec.status == "failed":
                    dur_str = ""
                else:
                    if rec.duration:
                        dur_str = f" `[{format_time(rec.played_seconds)} / {format_time(rec.duration)}]`"
                    else:
                        dur_str = f" `[{format_time(rec.played_seconds)}]`"
                track_lines.append(
                    f"{idx}. {badge} — **{title_md}**{dur_str} • {safe_name(rec.requested_by, 24)}"
                )

            overhead_first = len(header_md) + len(stats_md) + 220
            first_budget = max(800, MAX_RECAP_CHARS - overhead_first)
            next_budget = MAX_RECAP_CHARS - 260
            chunks = _chunk_lines(track_lines, first_budget, next_budget)

            views: list[SessionRecapView] = []
            for idx, chunk in enumerate(chunks):
                is_first = idx == 0
                is_last = idx == len(chunks) - 1
                title_line = (
                    f"**Songs Played ({len(session.tracks)})**"
                    if is_first
                    else f"**Songs Played (cont. — part {idx + 1}/{len(chunks)})**"
                )
                songs_block = title_line + "\n" + "\n".join(chunk)
                blocks = [header_md, stats_md, songs_block] if is_first else [songs_block]
                views.append(
                    SessionRecapView(
                        text_blocks=blocks,
                        recap_id=recap_id,
                        saveable_count=saveable_count,
                        played_count=played_count,
                        show_save_controls=is_last,
                    )
                )

            await self._deliver_recap_views(
                guild,
                views,
                msg=msg,
                target_channel=target_channel,
                edit_interaction=edit_interaction,
            )

    async def _deliver_recap_views(
        self,
        guild: discord.Guild,
        views: list[SessionRecapView],
        *,
        msg: discord.Message | None,
        target_channel: discord.abc.Messageable | None,
        edit_interaction: discord.Interaction | None,
    ) -> None:
        if not views:
            return
        first_view = views[0]
        extra_views = views[1:]

        delivered = False

        if edit_interaction is not None:
            try:
                await edit_interaction.edit_original_response(
                    view=first_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                delivered = True
            except discord.HTTPException as exc:
                log.warning("Failed to edit recap interaction in guild %s: %s", guild.id, exc)

        if not delivered and msg is not None:
            try:
                await msg.edit(
                    view=first_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                delivered = True
            except discord.HTTPException as msg_exc:
                log.warning("Fallback message edit failed in guild %s: %s", guild.id, msg_exc)

        if not delivered and target_channel is not None:
            await target_channel.send(
                view=first_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        if target_channel is not None:
            for extra in extra_views:
                try:
                    await target_channel.send(
                        view=extra,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException as exc:
                    log.warning("Failed to send recap continuation in guild %s: %s", guild.id, exc)

    def _start_idle_timer(
        self,
        guild: discord.Guild,
        text_channel: discord.abc.Messageable | None,
    ) -> None:
        self._cancel_idle_timer(guild.id)

        timeout = int(get_setting("idle_timeout_seconds", 180))
        if timeout <= 0:
            return

        async def _disconnect_after_idle() -> None:
            try:
                await asyncio.sleep(timeout)
                if guild.id in self._stopping_guilds:
                    return
                vc = guild.voice_client
                if (
                    isinstance(vc, discord.VoiceClient)
                    and vc.is_connected()
                    and not vc.is_playing()
                    and not vc.is_paused()
                    and not self._get_queue(guild.id)
                ):
                    log.info(
                        "Idle timeout (%ss) reached in guild %s; stopping session.",
                        timeout,
                        guild.id,
                    )
                    await self._stop_session(
                        guild,
                        vc,
                        end_reason=f"Left voice after {timeout}s of inactivity.",
                        text_channel=text_channel,
                    )
            except asyncio.CancelledError:
                log.warning("Idle disconnect task was cancelled in guild %s.", guild.id)
            except Exception:
                log.exception("Idle disconnect failed in guild %s.", guild.id)
            finally:
                if self.idle_tasks.get(guild.id) is asyncio.current_task():
                    self.idle_tasks.pop(guild.id, None)

        self.idle_tasks[guild.id] = self.bot.loop.create_task(_disconnect_after_idle())

    async def _start_track(
        self,
        guild: discord.Guild,
        track: Track,
        text_channel: discord.abc.Messageable | None,
    ) -> None:
        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            self.now_playing[guild.id] = None
            self.playback_states.pop(guild.id, None)
            return

        self._cancel_idle_timer(guild.id)
        session = self._ensure_session(guild, vc)
        token = self._bump_token(guild.id)

        try:
            info = await asyncio.to_thread(resolve_track_info, track.webpage_url)
            stream_url = info["url"]
            if not info.get("is_live") and info.get("duration"):
                track.duration = int(info["duration"])
            elif info.get("is_live"):
                track.duration = None
            if not track.thumbnail and info.get("thumbnail"):
                track.thumbnail = info["thumbnail"]
        except Exception as exc:
            log.exception("Failed to extract stream for %s", track.title)
            session.tracks.append(
                SessionTrackRecord(
                    title=track.title,
                    webpage_url=track.webpage_url,
                    requested_by=track.requested_by,
                    duration=track.duration,
                    thumbnail=track.thumbnail,
                    status="failed",
                    played_seconds=0.0,
                )
            )
            if text_channel:
                await text_channel.send(
                    f"Skipped **{safe_label(track.title, 70)}** (extraction failed: `{exc}`).",
                    delete_after=10.0,
                )
            if self._play_tokens.get(guild.id) == token:
                await self._play_next(guild, text_channel)
            return

        vc = guild.voice_client
        if (
            self._play_tokens.get(guild.id) != token
            or not isinstance(vc, discord.VoiceClient)
            or not vc.is_connected()
        ):
            return

        default_vol = max(1, min(100, int(get_setting("default_volume", 100)))) / 100.0
        raw_source = discord.FFmpegPCMAudio(stream_url, **FFMPEG_OPTIONS)
        source = discord.PCMVolumeTransformer(raw_source, volume=default_vol)

        record = SessionTrackRecord(
            title=track.title,
            webpage_url=track.webpage_url,
            requested_by=track.requested_by,
            duration=track.duration,
            thumbnail=track.thumbnail,
            status="playing",
            played_seconds=0.0,
        )
        session.tracks.append(record)
        session.current_record = record
        self._record_listeners(guild, vc)

        self.now_playing[guild.id] = track
        self.playback_states[guild.id] = PlaybackState(
            started_at=time.monotonic(),
            elapsed_before_pause=0.0,
            paused=False,
        )

        def _after_play(error: Exception | None) -> None:
            if error:
                log.error("Playback error in guild %s: %s", guild.id, error)
            if not self.bot.loop.is_closed():
                self.bot.loop.call_soon_threadsafe(
                    asyncio.create_task,
                    self._on_track_end(guild, text_channel, token),
                )

        vc.play(source, after=_after_play)

        await self._update_player_message(
            guild,
            text_channel=text_channel,
            bump_if_buried=True,
        )

    async def _on_track_end(
        self,
        guild: discord.Guild,
        text_channel: discord.abc.Messageable | None,
        expected_token: int,
    ) -> None:
        if self._play_tokens.get(guild.id) != expected_token:
            return
        if guild.id in self._stopping_guilds:
            return

        self._finalize_current_track(guild.id, "played")
        current = self.now_playing.get(guild.id)
        loop_mode = self.loop_modes.get(guild.id, "off")

        if loop_mode == "track" and current is not None:
            await self._start_track(guild, current, text_channel)
            return

        if current is not None:
            self._get_history(guild.id).append(current)
            if loop_mode == "queue":
                self._get_queue(guild.id).append(current)

        await self._play_next(guild, text_channel)

    async def _play_next(
        self,
        guild: discord.Guild,
        text_channel: discord.abc.Messageable | None,
    ) -> None:
        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            self.now_playing[guild.id] = None
            self.playback_states.pop(guild.id, None)
            return

        queue = self._get_queue(guild.id)
        if not queue:
            self._bump_token(guild.id)
            self.now_playing[guild.id] = None
            self.playback_states.pop(guild.id, None)
            timeout = int(get_setting("idle_timeout_seconds", 180))
            wait_hint = (
                f"Leaving in {timeout}s if idle — use `/play` to continue."
                if timeout > 0
                else "Use `/play` to keep playing."
            )
            await self._update_player_message(
                guild,
                text_channel=text_channel,
                status_override=f"⏹️ Queue Finished — {wait_hint}",
            )
            self._start_idle_timer(guild, text_channel)
            return

        next_track = queue.popleft()
        await self._start_track(guild, next_track, text_channel)

    async def _stop_session(
        self,
        guild: discord.Guild,
        vc: discord.VoiceClient | None,
        *,
        end_reason: str = "Playback stopped.",
        edit_interaction: discord.Interaction | None = None,
        text_channel: discord.abc.Messageable | None = None,
    ) -> None:
        if edit_interaction is not None and not edit_interaction.response.is_done():
            await edit_interaction.response.defer()

        if guild.id in self._stopping_guilds:
            return
        self._stopping_guilds.add(guild.id)

        try:
            self._finalize_current_track(guild.id, "stopped")
            self._bump_token(guild.id)
            self._cancel_idle_timer(guild.id)
            self._get_queue(guild.id).clear()
            self._get_history(guild.id).clear()
            self.now_playing[guild.id] = None
            self.playback_states.pop(guild.id, None)
            self.loop_modes.pop(guild.id, None)

            target_channel = text_channel or self.text_channels.get(guild.id)
            if vc and vc.is_connected():
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                try:
                    await asyncio.wait_for(vc.disconnect(), timeout=10.0)
                except Exception:
                    log.exception(
                        "Error disconnecting voice client in guild %s; continuing to recap.",
                        guild.id,
                    )
            log.info("Voice disconnect finished in guild %s; publishing recap.", guild.id)
            try:
                await self._publish_session_recap(
                    guild,
                    target_channel,
                    end_reason=end_reason,
                    edit_interaction=edit_interaction,
                )
            except Exception:
                log.exception(
                    "Failed to publish session recap in guild %s.",
                    guild.id,
                )
        finally:
            self._stopping_guilds.discard(guild.id)

    async def enqueue_tracks(
        self,
        interaction: discord.Interaction,
        tracks: list[Track],
    ) -> tuple[int, int]:
        """Connects to voice (if needed), appends tracks honoring max_queue_size,
        updates/bumps the player box or starts playback, and returns (added, skipped)."""
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return (0, len(tracks))

        voice_state = interaction.user.voice
        if not voice_state or not voice_state.channel:
            raise ValueError("Join a voice channel first.")

        max_queue = int(get_setting("max_queue_size", 50))
        queue = self._get_queue(guild.id)
        if max_queue > 0:
            room = max(0, max_queue - len(queue))
            to_add = tracks[:room]
            skipped = len(tracks) - len(to_add)
        else:
            to_add = list(tracks)
            skipped = 0

        if not to_add:
            return (0, skipped)

        if interaction.channel is not None and (
            guild.id not in self.text_channels
            or (
                not self.now_playing.get(guild.id)
                and self.sessions.get(guild.id) is None
            )
        ):
            self.text_channels[guild.id] = interaction.channel

        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            vc = await voice_state.channel.connect()
        elif vc.channel != voice_state.channel:
            await vc.move_to(voice_state.channel)

        for track in to_add:
            queue.append(track)

        self._cancel_idle_timer(guild.id)
        if self.sessions.get(guild.id) is not None:
            self._record_listeners(guild, vc)

        player_channel = self.text_channels.get(guild.id) or interaction.channel
        if vc.is_playing() or vc.is_paused() or self.now_playing.get(guild.id):
            await self._update_player_message(
                guild,
                text_channel=player_channel,
                bump_if_buried=True,
                ignore_cooldown=True,
            )
        else:
            await self._play_next(guild, player_channel)

        return (len(to_add), skipped)

    async def handle_player_button(
        self,
        interaction: discord.Interaction,
        action: str,
    ) -> None:
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use these controls inside a server.", ephemeral=_is_ephemeral()
            )
            return

        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            await interaction.response.send_message(
                "I'm not connected to a voice channel right now.", ephemeral=_is_ephemeral()
            )
            return

        user_voice = interaction.user.voice
        if not user_voice or user_voice.channel != vc.channel:
            await interaction.response.send_message(
                "Join my voice channel to use the player controls.", ephemeral=_is_ephemeral()
            )
            return

        text_channel = self.text_channels.get(guild.id) or interaction.channel

        if action == "play_pause":
            state = self.playback_states.get(guild.id)
            if not state:
                await interaction.response.send_message(
                    "Nothing is playing right now.", ephemeral=_is_ephemeral()
                )
                return

            if vc.is_paused() or state.paused:
                state.started_at = time.monotonic()
                state.paused = False
                if vc.is_paused():
                    vc.resume()
            elif vc.is_playing():
                state.elapsed_before_pause = state.elapsed_seconds()
                state.started_at = None
                state.paused = True
                vc.pause()
            else:
                await interaction.response.send_message(
                    "Nothing is playing right now.", ephemeral=_is_ephemeral()
                )
                return

            view = self._build_player_view(guild)
            await interaction.response.edit_message(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if action == "stop":
            await self._stop_session(
                guild,
                vc,
                end_reason=f"Stopped by {safe_name(interaction.user.display_name)}.",
                edit_interaction=interaction,
            )
            return

        if action == "skip":
            await interaction.response.defer()
            self._finalize_current_track(guild.id, "skipped")
            current = self.now_playing.get(guild.id)
            if current:
                self._get_history(guild.id).append(current)
                if self.loop_modes.get(guild.id, "off") == "queue":
                    self._get_queue(guild.id).append(current)
            self._bump_token(guild.id)
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await self._play_next(guild, text_channel)
            return

        if action == "back":
            history = self._get_history(guild.id)
            if not history:
                await interaction.response.send_message(
                    "There is no previous song to go back to.", ephemeral=_is_ephemeral()
                )
                return

            await interaction.response.defer()
            self._finalize_current_track(guild.id, "went_back")
            prev_track = history.pop()
            current = self.now_playing.get(guild.id)
            if current:
                self._get_queue(guild.id).appendleft(current)
            self._bump_token(guild.id)
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await self._start_track(guild, prev_track, text_channel)
            return

        if action == "loop":
            current_mode = self.loop_modes.get(guild.id, "off")
            if current_mode not in LOOP_CYCLE:
                current_mode = "off"
            next_mode = LOOP_CYCLE[(LOOP_CYCLE.index(current_mode) + 1) % len(LOOP_CYCLE)]
            self.loop_modes[guild.id] = next_mode
            view = self._build_player_view(guild)
            await interaction.response.edit_message(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if action == "shuffle":
            queue = self._get_queue(guild.id)
            if len(queue) < 2:
                await interaction.response.send_message(
                    "Need at least 2 songs in **Up Next** to shuffle.",
                    ephemeral=_is_ephemeral(),
                )
                return

            original = list(queue)
            shuffled = original.copy()
            if len(shuffled) == 2:
                shuffled.reverse()
            else:
                for _ in range(5):
                    random.shuffle(shuffled)
                    if shuffled != original:
                        break
            queue.clear()
            queue.extend(shuffled)

            view = self._build_player_view(guild)
            await interaction.response.edit_message(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild

        # Clean up this guild only if the bot itself is forcibly disconnected
        if (
            self.bot.user
            and member.id == self.bot.user.id
            and before.channel is not None
            and after.channel is None
        ):
            if guild.id not in self._stopping_guilds:
                if guild.id in self.sessions:
                    await self._stop_session(
                        guild,
                        None,
                        end_reason="Disconnected from the voice channel.",
                    )
                else:
                    self._bump_token(guild.id)
                    self._cancel_idle_timer(guild.id)
                    self._cancel_bump_task(guild.id)
                    self._get_queue(guild.id).clear()
                    self._get_history(guild.id).clear()
                    self.now_playing[guild.id] = None
                    self.playback_states.pop(guild.id, None)
                    self.loop_modes.pop(guild.id, None)
            return

        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected() or not vc.channel:
            return

        if not member.bot and after.channel == vc.channel:
            session = self.sessions.get(guild.id)
            if session is not None:
                session.listeners[member.id] = member.display_name

        if before.channel != vc.channel and after.channel != vc.channel:
            return

        if not get_setting("leave_if_empty", True):
            return

        listeners = [m for m in vc.channel.members if not m.bot]
        if listeners:
            return

        await self._stop_session(
            guild,
            vc,
            end_reason="Everyone left the voice channel.",
        )

    @app_commands.command(
        name="play",
        description="Play a song or add it to the queue (URL or search).",
    )
    @app_commands.describe(query="YouTube URL or search terms")
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use this command in a server.", ephemeral=_is_ephemeral()
            )
            return

        voice_state = interaction.user.voice
        if not voice_state or not voice_state.channel:
            await interaction.response.send_message(
                "Join a voice channel first.", ephemeral=_is_ephemeral()
            )
            return

        max_queue = int(get_setting("max_queue_size", 50))
        queue = self._get_queue(interaction.guild.id)
        if max_queue > 0 and len(queue) >= max_queue:
            await interaction.response.send_message(
                f"The queue is full (**{max_queue}** songs max). Wait for a track to finish or `/skip` one first.",
                ephemeral=_is_ephemeral(),
            )
            return

        eph = _is_ephemeral()
        yt_link = inspect_youtube_url(query)

        if yt_link.is_playlist and yt_link.playlist_url:
            view = YouTubePlaylistChoiceView(
                author_id=interaction.user.id,
                has_single_video=bool(yt_link.video_url),
            )
            prompt_text = (
                "This link includes a YouTube playlist. Do you want to queue the whole playlist or just this song?"
                if yt_link.video_url
                else "This is a YouTube playlist link. Do you want to queue the whole playlist or just the first song?"
            )
            # Keep the choice prompt ephemeral so only the requester sees the buttons
            await interaction.response.send_message(
                prompt_text, view=view, ephemeral=_is_ephemeral()
            )
            timed_out = await view.wait()
            if timed_out or view.choice is None:
                view.disable_all()
                try:
                    await interaction.edit_original_response(
                        content="Timed out waiting for your choice — nothing was added.",
                        view=view,
                    )
                except discord.HTTPException:
                    pass
                return

            if view.choice == "playlist":
                try:
                    tracks, unavailable, truncated = await asyncio.to_thread(
                        resolve_playlist_entries,
                        yt_link.playlist_url,
                        requested_by=interaction.user.display_name,
                    )
                except Exception as exc:
                    log.exception("Playlist load failed for %s", yt_link.playlist_url)
                    await interaction.edit_original_response(
                        content=f"Could not load that playlist: `{exc}`",
                        view=None,
                    )
                    return

                if not tracks:
                    await interaction.edit_original_response(
                        content="No playable tracks were found in that playlist.",
                        view=None,
                    )
                    return

                try:
                    added, skipped = await self.enqueue_tracks(interaction, tracks)
                except Exception as exc:
                    await interaction.edit_original_response(
                        content=f"Could not queue playlist: `{exc}`",
                        view=None,
                    )
                    return

                if added == 0:
                    await interaction.edit_original_response(
                        content=f"The queue filled up (**{max_queue}** songs max).",
                        view=None,
                    )
                    return

                notes = []
                if skipped > 0:
                    notes.append(f"{skipped} skipped due to queue limit")
                if unavailable > 0:
                    notes.append(f"{unavailable} unavailable skipped")
                if truncated:
                    notes.append(f"capped at first {MAX_PLAYLIST_FETCH} entries")

                if eph and not notes:
                    try:
                        await interaction.delete_original_response()
                    except discord.HTTPException:
                        pass
                else:
                    suffix = f" ({'; '.join(notes)})" if notes else ""
                    await interaction.edit_original_response(
                        content=f"Queued **{added}** song(s) from the playlist{suffix}.",
                        view=None,
                    )
                return

            # view.choice == "single"
            try:
                if yt_link.video_url:
                    info = await asyncio.to_thread(resolve_track_info, yt_link.video_url)
                else:
                    info = await asyncio.to_thread(
                        resolve_first_playlist_track, yt_link.playlist_url
                    )
            except Exception as exc:
                log.exception("Single-track lookup failed for %s", query)
                await interaction.edit_original_response(
                    content=f"Could not find or load that track: `{exc}`",
                    view=None,
                )
                return

            duration = (
                None
                if info.get("is_live")
                else (int(info["duration"]) if info.get("duration") else None)
            )
            track = Track(
                title=info.get("title", "Unknown title"),
                webpage_url=info.get("webpage_url") or yt_link.video_url or query,
                requested_by=interaction.user.display_name,
                duration=duration,
                thumbnail=info.get("thumbnail"),
            )
            try:
                added, _ = await self.enqueue_tracks(interaction, [track])
            except Exception as exc:
                await interaction.edit_original_response(
                    content=f"Could not join voice: `{exc}`",
                    view=None,
                )
                return

            if added == 0:
                await interaction.edit_original_response(
                    content=f"The queue filled up (**{max_queue}** songs max).",
                    view=None,
                )
                return

            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass
            return

        # Standard single video, Mix/Radio fallback, or search query
        await interaction.response.defer(ephemeral=eph)
        try:
            if yt_link.is_mix and not yt_link.video_url and yt_link.playlist_url:
                info = await asyncio.to_thread(
                    resolve_first_playlist_track, yt_link.playlist_url
                )
            else:
                target = yt_link.video_url or query
                info = await asyncio.to_thread(resolve_track_info, target)
        except Exception as exc:
            log.exception("Search failed for %s", query)
            await interaction.followup.send(
                f"Could not find or load that track: `{exc}`", ephemeral=eph
            )
            return

        duration = (
            None
            if info.get("is_live")
            else (int(info["duration"]) if info.get("duration") else None)
        )
        track = Track(
            title=info.get("title", "Unknown title"),
            webpage_url=info.get("webpage_url") or yt_link.video_url or query,
            requested_by=interaction.user.display_name,
            duration=duration,
            thumbnail=info.get("thumbnail"),
        )

        try:
            added, _ = await self.enqueue_tracks(interaction, [track])
        except Exception as exc:
            await interaction.followup.send(f"Could not join voice: `{exc}`", ephemeral=eph)
            return

        if added == 0:
            await interaction.followup.send(
                f"The queue filled up (**{max_queue}** songs max).", ephemeral=eph
            )
            return

        if yt_link.is_mix:
            await interaction.followup.send(
                f"YouTube Mix link detected — queued just **{safe_label(track.title, 70)}**.",
                ephemeral=eph,
            )
            return

        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass

    @app_commands.command(name="skip", description="Skip the currently playing track.")
    async def skip(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        vc = interaction.guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not (vc.is_playing() or vc.is_paused()):
            await interaction.response.send_message(
                "Nothing is playing right now.", ephemeral=_is_ephemeral()
            )
            return

        await interaction.response.send_message("Skipped.", ephemeral=_is_ephemeral())
        self._finalize_current_track(interaction.guild.id, "skipped")
        current = self.now_playing.get(interaction.guild.id)
        if current:
            self._get_history(interaction.guild.id).append(current)
            if self.loop_modes.get(interaction.guild.id, "off") == "queue":
                self._get_queue(interaction.guild.id).append(current)
        self._bump_token(interaction.guild.id)
        vc.stop()
        text_channel = self.text_channels.get(interaction.guild.id) or interaction.channel
        await self._play_next(interaction.guild, text_channel)

    @app_commands.command(name="queue", description="Show the full music queue.")
    async def queue_cmd(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        current = self.now_playing.get(interaction.guild.id)
        queue = list(self._get_queue(interaction.guild.id))

        if not current and not queue:
            await interaction.response.send_message("The queue is empty.", ephemeral=_is_ephemeral())
            return

        lines = []
        if current:
            dur = f" `[{format_time(current.duration)}]`" if current.duration else ""
            lines.append(
                f"**Now Playing:** {safe_label(current.title, 70)}{dur} — {safe_name(current.requested_by)}"
            )
        for idx, track in enumerate(queue[:25], start=1):
            dur = f" `[{format_time(track.duration)}]`" if track.duration else ""
            lines.append(
                f"{idx}. {safe_label(track.title, 65)}{dur} — {safe_name(track.requested_by)}"
            )
        if len(queue) > 25:
            lines.append(f"…and {len(queue) - 25} more.")

        embed = discord.Embed(
            title="Music Queue",
            description="\n".join(lines)[:4000],
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=_is_ephemeral())

    @app_commands.command(
        name="stop",
        description="Stop playback, clear the queue, and disconnect.",
    )
    async def stop(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        vc = interaction.guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            await interaction.response.send_message(
                "Not connected to voice.", ephemeral=_is_ephemeral()
            )
            return
        await interaction.response.defer(ephemeral=_is_ephemeral())
        await self._stop_session(
            interaction.guild,
            vc,
            end_reason=f"Stopped by {safe_name(interaction.user.display_name)}.",
        )
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass

    def _collect_history_entries(
        self,
        guild_id: int,
        *,
        search: str | None = None,
        limit: int = 50,
    ) -> tuple[list[dict], int]:
        needle = search.strip().lower() if search and search.strip() else ""
        entries: list[dict] = []
        total_matches = 0

        def _matches(title: str, requester: str) -> bool:
            if not needle:
                return True
            return needle in title.lower() or needle in requester.lower()

        # 1. Active session tracks (newest first)
        session = self.sessions.get(guild_id)
        if session and session.tracks:
            for rec in reversed(session.tracks):
                if not _matches(rec.title, rec.requested_by):
                    continue
                total_matches += 1
                if len(entries) < limit:
                    entries.append(
                        {
                            "title": rec.title,
                            "webpage_url": rec.webpage_url,
                            "duration": rec.duration,
                            "requested_by": rec.requested_by,
                            "status": rec.status,
                            "timestamp": None,
                        }
                    )

        # 2. Past saved session recaps (newest session first, newest track first)
        for recap in list_session_recaps(guild_id, limit=MAX_RECAP_SCAN):
            created_at = recap.get("created_at")
            for item in reversed(recap.get("tracks", [])):
                title = str(item.get("title") or "Unknown title")
                requester = str(item.get("requested_by") or "Unknown")
                if not _matches(title, requester):
                    continue
                total_matches += 1
                if len(entries) < limit:
                    entries.append(
                        {
                            "title": title,
                            "webpage_url": str(item.get("webpage_url") or ""),
                            "duration": item.get("duration"),
                            "requested_by": requester,
                            "status": str(item.get("status") or "played"),
                            "timestamp": created_at,
                        }
                    )

        return entries, total_matches

    async def _remove_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[int]]:
        if not interaction.guild:
            return []
        queue = list(self._get_queue(interaction.guild.id))
        needle = current.strip().lower()
        choices: list[app_commands.Choice[int]] = []
        for idx, track in enumerate(queue, start=1):
            if (
                needle
                and needle not in str(idx)
                and needle not in track.title.lower()
                and needle not in track.requested_by.lower()
            ):
                continue
            label = f"{idx}. {safe_label(track.title, 70)} — {safe_label(track.requested_by, 20)}"
            choices.append(app_commands.Choice(name=label[:100], value=idx))
            if len(choices) >= 25:
                break
        return choices

    @app_commands.command(
        name="remove",
        description="Remove an upcoming song from the queue by its position.",
    )
    @app_commands.describe(
        position="Position shown under Up Next (does not remove the currently playing song)"
    )
    @app_commands.autocomplete(position=_remove_autocomplete)
    async def remove(
        self,
        interaction: discord.Interaction,
        position: app_commands.Range[int, 1, None],
    ) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use this command in a server.", ephemeral=True
            )
            return

        vc = interaction.guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected():
            user_voice = interaction.user.voice
            if not user_voice or user_voice.channel != vc.channel:
                await interaction.response.send_message(
                    "Join my voice channel to edit the queue.", ephemeral=True
                )
                return

        queue = self._get_queue(interaction.guild.id)
        if not queue:
            await interaction.response.send_message(
                "The **Up Next** queue is empty.", ephemeral=True
            )
            return

        if position < 1 or position > len(queue):
            await interaction.response.send_message(
                f"Invalid position `#{position}`. There are **{len(queue)}** song(s) in **Up Next**.",
                ephemeral=True,
            )
            return

        target_idx = position - 1
        removed = queue[target_idx]
        del queue[target_idx]

        await interaction.response.send_message(
            f"Removed **#{position}**: **{safe_label(removed.title, 70)}** from the queue.",
            ephemeral=_is_ephemeral(),
        )
        player_channel = self.text_channels.get(interaction.guild.id) or interaction.channel
        await self._update_player_message(
            interaction.guild,
            text_channel=player_channel,
        )

    @app_commands.command(
        name="clear",
        description="Remove all upcoming songs from the queue (current song keeps playing).",
    )
    async def clear(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use this command in a server.", ephemeral=True
            )
            return

        vc = interaction.guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected():
            user_voice = interaction.user.voice
            if not user_voice or user_voice.channel != vc.channel:
                await interaction.response.send_message(
                    "Join my voice channel to clear the queue.", ephemeral=True
                )
                return

        queue = self._get_queue(interaction.guild.id)
        if not queue:
            await interaction.response.send_message(
                "The **Up Next** queue is already empty.", ephemeral=True
            )
            return

        cleared_count = len(queue)
        queue.clear()

        note = ""
        if self.loop_modes.get(interaction.guild.id, "off") == "queue":
            self.loop_modes[interaction.guild.id] = "off"
            note = " (Turned off **Loop: Queue** so the current song won't re-queue itself.)"

        await interaction.response.send_message(
            f"Cleared **{cleared_count}** song(s) from **Up Next**.{note}",
            ephemeral=_is_ephemeral(),
        )
        player_channel = self.text_channels.get(interaction.guild.id) or interaction.channel
        await self._update_player_message(
            interaction.guild,
            text_channel=player_channel,
        )

    @app_commands.command(
        name="history",
        description="View songs played previously in this server.",
    )
    @app_commands.describe(
        search="Optional filter by song title or requester name",
        limit="Maximum number of recent songs to browse (default: 50)",
    )
    async def history_cmd(
        self,
        interaction: discord.Interaction,
        search: str | None = None,
        limit: app_commands.Range[int, 1, 100] = 50,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "Use this command in a server.", ephemeral=True
            )
            return

        clean_search = search.strip() if search and search.strip() else None
        entries, total_matches = self._collect_history_entries(
            interaction.guild.id,
            search=clean_search,
            limit=limit,
        )
        if not entries:
            msg = (
                f"No played songs matched **{safe_label(clean_search, 40)}**."
                if clean_search
                else "No songs have been recorded yet."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        pager = _HistoryPageView(
            entries=entries,
            total_matches=total_matches,
            search=clean_search,
        )
        eph = _is_ephemeral()
        if pager.max_page > 0:
            await interaction.response.send_message(
                embed=pager.build_embed(),
                view=pager,
                ephemeral=eph,
            )
            try:
                pager.message = await interaction.original_response()
            except discord.HTTPException:
                pass
        else:
            await interaction.response.send_message(
                embed=pager.build_embed(),
                ephemeral=eph,
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MusicCog(bot))