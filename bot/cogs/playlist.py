import asyncio
import logging
import random

import discord
from discord import app_commands
from discord.ext import commands
from bot.config_store import get_setting

from bot.cogs.music import (
    MAX_PLAYLIST_FETCH,
    MusicCog,
    Track,
    YouTubePlaylistChoiceView,
    format_duration_words,
    format_time,
    inspect_youtube_url,
    resolve_first_playlist_track,
    resolve_playlist_entries,
    resolve_track_info,
    safe_label,
    safe_name,
)
from bot.playlist_store import (
    add_track_to_playlist,
    add_tracks_to_playlist_batch,
    autocomplete_playlist_names,
    create_playlist,
    delete_playlist,
    get_playlist,
    get_playlist_tracks,
    list_playlists,
    remove_track_from_playlist,
    rename_playlist,
)

log = logging.getLogger("mediabot.playlist")

PAGE_SIZE = 15

def _is_ephemeral() -> bool:
    return bool(get_setting("ephemeral_responses", True))

def _save_tracks_batch(
    playlist_id: int,
    tracks: list[Track],
    added_by: str,
) -> tuple[int, int]:
    payload = [
        {
            "title": track.title,
            "webpage_url": track.webpage_url,
            "duration": track.duration,
            "thumbnail": track.thumbnail,
        }
        for track in tracks
    ]
    return add_tracks_to_playlist_batch(playlist_id, payload, added_by)

class _PlaylistPageView(discord.ui.View):
    def __init__(
        self,
        title: str,
        owner_name: str,
        tracks: list[dict],
        total_duration: int,
    ) -> None:
        super().__init__(timeout=120.0)
        self.title = title
        self.owner_name = owner_name
        self.tracks = tracks
        self.total_duration = total_duration
        self.page = 0
        self.max_page = max(0, (len(tracks) - 1) // PAGE_SIZE)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.max_page

    def build_embed(self) -> discord.Embed:
        start = self.page * PAGE_SIZE
        slice_tracks = self.tracks[start : start + PAGE_SIZE]
        lines = []
        for item in slice_tracks:
            dur = f" `[{format_time(item['duration'])}]`" if item.get("duration") else ""
            title_safe = safe_label(item["title"], 62)
            url = item["webpage_url"]
            title_md = (
                f"[{title_safe}]({url})"
                if url.startswith(("http://", "https://"))
                else title_safe
            )
            lines.append(
                f"{item['position']}. **{title_md}**{dur} — {safe_name(item['added_by'], 24)}"
            )

        dur_text = format_duration_words(self.total_duration) if self.total_duration else "Live / unknown"
        embed = discord.Embed(
            title=f"🎶 Playlist: {self.title}",
            description="\n".join(lines)[:4000] if lines else "*This playlist is empty.*",
            color=discord.Color.blurple(),
        )
        footer = f"{len(self.tracks)} song(s) • {dur_text} • Created by {self.owner_name}"
        if self.max_page > 0:
            footer += f" • Page {self.page + 1}/{self.max_page + 1}"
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


@app_commands.guild_only()
class PlaylistCog(commands.GroupCog, group_name="playlist"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _can_edit(self, member: discord.Member, owner_id: int) -> bool:
        return member.id == owner_id or member.guild_permissions.administrator

    async def _name_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        names = autocomplete_playlist_names(interaction.guild.id, current)
        return [app_commands.Choice(name=n, value=n) for n in names]

    @app_commands.command(name="create", description="Create a new empty playlist.")
    @app_commands.describe(name="Name for your new playlist")
    async def create(self, interaction: discord.Interaction, name: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        try:
            playlist = create_playlist(
                interaction.guild.id,
                name,
                interaction.user.id,
                interaction.user.display_name,
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=_is_ephemeral())
            return

        await interaction.response.send_message(
            f"Created playlist **{playlist['name']}**. Add songs with `/playlist add name:{playlist['name']} query:...` or `/playlist add-current`.",
            ephemeral=_is_ephemeral(),
        )

    @app_commands.command(name="list", description="List all saved playlists in this server.")
    async def list_cmd(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        items = list_playlists(interaction.guild.id)
        if not items:
            await interaction.response.send_message(
                "No playlists saved yet. Create one with `/playlist create` or save a music session recap.",
                ephemeral=_is_ephemeral(),
            )
            return

        lines = []
        for p in items[:25]:
            dur = format_duration_words(p["total_duration"]) if p["total_duration"] else "0s"
            lines.append(
                f"• **{safe_name(p['name'], 50)}** — `{p['track_count']}` song(s) (`{dur}`) • by {safe_name(p['owner_name'], 24)}"
            )
        if len(items) > 25:
            lines.append(f"-# …and {len(items) - 25} more.")

        embed = discord.Embed(
            title="🎶 Server Playlists",
            description="\n".join(lines)[:4000],
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=_is_ephemeral())

    @app_commands.command(name="view", description="View the songs inside a playlist.")
    @app_commands.describe(name="Playlist name")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def view(self, interaction: discord.Interaction, name: str) -> None:
        if not interaction.guild:
            return
        playlist = get_playlist(interaction.guild.id, name)
        if not playlist:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return

        tracks = get_playlist_tracks(playlist["id"])
        total_dur = sum(t["duration"] for t in tracks if t.get("duration"))
        pager = _PlaylistPageView(playlist["name"], playlist["owner_name"], tracks, total_dur)
        if pager.max_page > 0:
            await interaction.response.send_message(
                embed=pager.build_embed(), view=pager, ephemeral=_is_ephemeral()
            )
        else:
            await interaction.response.send_message(
                embed=pager.build_embed(), ephemeral=_is_ephemeral()
            )

    async def _finish_prompt(
            self,
            interaction: discord.Interaction,
            content: str,
            eph: _is_ephemeral,
        ) -> None:
            # Followups to an ephemeral prompt stay forced ephemeral by Discord,
            # so in public mode delete the prompt and post directly to the channel.
            if not eph and interaction.channel is not None:
                try:
                    await interaction.channel.send(
                        content, allowed_mentions=discord.AllowedMentions.none()
                    )
                    try:
                        await interaction.delete_original_response()
                    except discord.HTTPException:
                        pass
                    return
                except discord.HTTPException:
                    pass
            await interaction.edit_original_response(content=content, view=None)

    @app_commands.command(name="add", description="Add a song (URL or search) to a playlist.")
    @app_commands.describe(name="Playlist name", query="YouTube URL or search terms")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def add(self, interaction: discord.Interaction, name: str, query: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        playlist = get_playlist(interaction.guild.id, name)
        if not playlist:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return
        if not self._can_edit(interaction.user, playlist["owner_id"]):
            await interaction.response.send_message(
                "Only the playlist creator or an administrator can edit it.",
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
                f"This link includes a YouTube playlist. Add the whole playlist or just this song to **{playlist['name']}**?"
                if yt_link.video_url
                else f"This is a YouTube playlist link. Add the whole playlist or just the first song to **{playlist['name']}**?"
            )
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
                    log.exception("Playlist add lookup failed for %s", yt_link.playlist_url)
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
                    first_pos, last_pos = await asyncio.to_thread(
                        _save_tracks_batch,
                        playlist["id"],
                        tracks,
                        interaction.user.display_name,
                    )
                except Exception as exc:
                    log.exception("Failed saving playlist entries to %s", playlist["name"])
                    await interaction.edit_original_response(
                        content=f"Could not save playlist tracks: `{exc}`",
                        view=None,
                    )
                    return

                notes = []
                if unavailable > 0:
                    notes.append(f"{unavailable} unavailable skipped")
                if truncated:
                    notes.append(f"capped at first {MAX_PLAYLIST_FETCH} entries")
                suffix = f" ({'; '.join(notes)})" if notes else ""
                range_text = (
                    f"**#{first_pos}**"
                    if first_pos == last_pos
                    else f"**#{first_pos}–#{last_pos}**"
                )
                await self._finish_prompt(
                    interaction,
                    f"Added **{len(tracks)}** song(s) ({range_text}) to **{playlist['name']}**{suffix}.",
                    eph,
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
                log.exception("Playlist add single-track lookup failed for %s", query)
                await interaction.edit_original_response(
                    content=f"Could not find that track: `{exc}`",
                    view=None,
                )
                return

            duration = (
                None
                if info.get("is_live")
                else (int(info["duration"]) if info.get("duration") else None)
            )
            title = info.get("title", "Unknown title")
            pos = add_track_to_playlist(
                playlist["id"],
                title=title,
                webpage_url=info.get("webpage_url") or yt_link.video_url or query,
                duration=duration,
                thumbnail=info.get("thumbnail"),
                added_by=interaction.user.display_name,
            )
            await self._finish_prompt(
                interaction,
                f"Added **#{pos}**: **{safe_label(title, 70)}** to **{playlist['name']}**.",
                eph,
            )
            return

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
            log.exception("Playlist add lookup failed for %s", query)
            await interaction.followup.send(
                f"Could not find that track: `{exc}`", ephemeral=eph
            )
            return

        duration = (
            None
            if info.get("is_live")
            else (int(info["duration"]) if info.get("duration") else None)
        )
        title = info.get("title", "Unknown title")
        pos = add_track_to_playlist(
            playlist["id"],
            title=title,
            webpage_url=info.get("webpage_url") or yt_link.video_url or query,
            duration=duration,
            thumbnail=info.get("thumbnail"),
            added_by=interaction.user.display_name,
        )
        note = " *(YouTube Mix link — added just this song)*" if yt_link.is_mix else ""
        await interaction.followup.send(
            f"Added **#{pos}**: **{safe_label(title, 70)}** to **{playlist['name']}**.{note}",
            ephemeral=eph,
        )

    @app_commands.command(
        name="add-current",
        description="Add the currently playing song to a playlist.",
    )
    @app_commands.describe(name="Playlist name")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def add_current(self, interaction: discord.Interaction, name: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        music_cog = self.bot.get_cog("MusicCog")
        if not isinstance(music_cog, MusicCog):
            await interaction.response.send_message(
                "Music module is not loaded.", ephemeral=_is_ephemeral()
            )
            return
        current = music_cog.now_playing.get(interaction.guild.id)
        if not current:
            await interaction.response.send_message(
                "Nothing is playing right now.", ephemeral=_is_ephemeral()
            )
            return

        playlist = get_playlist(interaction.guild.id, name)
        if not playlist:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return
        if not self._can_edit(interaction.user, playlist["owner_id"]):
            await interaction.response.send_message(
                "Only the playlist creator or an administrator can edit it.", ephemeral=_is_ephemeral()
            )
            return

        pos = add_track_to_playlist(
            playlist["id"],
            title=current.title,
            webpage_url=current.webpage_url,
            duration=current.duration,
            thumbnail=current.thumbnail,
            added_by=interaction.user.display_name,
        )
        await interaction.response.send_message(
            f"Added **#{pos}**: **{safe_label(current.title, 70)}** to **{playlist['name']}**.",
            ephemeral=_is_ephemeral(),
        )

    @app_commands.command(
        name="remove",
        description="Remove a song from a playlist by its track number.",
    )
    @app_commands.describe(name="Playlist name", position="Track number shown in /playlist view")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def remove(
        self,
        interaction: discord.Interaction,
        name: str,
        position: app_commands.Range[int, 1, None],
    ) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        playlist = get_playlist(interaction.guild.id, name)
        if not playlist:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return
        if not self._can_edit(interaction.user, playlist["owner_id"]):
            await interaction.response.send_message(
                "Only the playlist creator or an administrator can edit it.", ephemeral=_is_ephemeral()
            )
            return

        removed = remove_track_from_playlist(playlist["id"], position)
        if not removed:
            await interaction.response.send_message(
                f"Track **#{position}** does not exist in **{playlist['name']}**.",
                ephemeral=_is_ephemeral(),
            )
            return
        await interaction.response.send_message(
            f"Removed **{safe_label(removed['title'], 70)}** from **{playlist['name']}**.",
            ephemeral=_is_ephemeral(),
        )

    @app_commands.command(name="rename", description="Rename one of your playlists.")
    @app_commands.describe(name="Current playlist name", new_name="New playlist name")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def rename(
        self, interaction: discord.Interaction, name: str, new_name: str
    ) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        playlist = get_playlist(interaction.guild.id, name)
        if not playlist:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return
        if not self._can_edit(interaction.user, playlist["owner_id"]):
            await interaction.response.send_message(
                "Only the playlist creator or an administrator can rename it.",
                ephemeral=_is_ephemeral(),
            )
            return

        try:
            updated = rename_playlist(interaction.guild.id, name, new_name)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=_is_ephemeral())
            return

        if not updated:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return
        await interaction.response.send_message(
            f"Renamed **{playlist['name']}** to **{updated['name']}**.", ephemeral=_is_ephemeral()
        )

    @app_commands.command(name="delete", description="Delete a playlist permanently.")
    @app_commands.describe(name="Playlist name")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def delete(self, interaction: discord.Interaction, name: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        playlist = get_playlist(interaction.guild.id, name)
        if not playlist:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return
        if not self._can_edit(interaction.user, playlist["owner_id"]):
            await interaction.response.send_message(
                "Only the playlist creator or an administrator can delete it.",
                ephemeral=_is_ephemeral(),
            )
            return

        delete_playlist(interaction.guild.id, name)
        await interaction.response.send_message(
            f"Deleted playlist **{playlist['name']}**.", ephemeral=_is_ephemeral()
        )

    @app_commands.command(
        name="play",
        description="Load a saved playlist into the queue and start playing.",
    )
    @app_commands.describe(name="Playlist name", shuffle="Shuffle tracks before queuing")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def play(
        self,
        interaction: discord.Interaction,
        name: str,
        shuffle: bool = False,
    ) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        music_cog = self.bot.get_cog("MusicCog")
        if not isinstance(music_cog, MusicCog):
            await interaction.response.send_message(
                "Music module is not loaded.", ephemeral=_is_ephemeral()
            )
            return

        voice_state = interaction.user.voice
        if not voice_state or not voice_state.channel:
            await interaction.response.send_message(
                "Join a voice channel first.", ephemeral=_is_ephemeral()
            )
            return

        playlist = get_playlist(interaction.guild.id, name)
        if not playlist:
            await interaction.response.send_message(
                f"Playlist **{name}** not found.", ephemeral=_is_ephemeral()
            )
            return

        rows = get_playlist_tracks(playlist["id"])
        if not rows:
            await interaction.response.send_message(
                f"Playlist **{playlist['name']}** is empty.", ephemeral=_is_ephemeral()
            )
            return

        if shuffle:
            random.shuffle(rows)

        tracks = [
            Track(
                title=r["title"],
                webpage_url=r["webpage_url"],
                requested_by=interaction.user.display_name,
                duration=r.get("duration"),
                thumbnail=r.get("thumbnail"),
            )
            for r in rows
        ]

        await interaction.response.defer(ephemeral=_is_ephemeral())
        try:
            added, skipped = await music_cog.enqueue_tracks(interaction, tracks)
        except Exception as exc:
            await interaction.followup.send(
                f"Could not start playlist: `{exc}`", ephemeral=_is_ephemeral()
            )
            return

        if added == 0:
            await interaction.followup.send(
                "The queue is full right now — wait for tracks to finish or `/skip` first.",
                ephemeral=_is_ephemeral(),
            )
            return

        if skipped > 0:
            await interaction.followup.send(
                f"Added **{added}** of **{len(tracks)}** songs from **{playlist['name']}** ({skipped} skipped due to queue limit).",
                ephemeral=_is_ephemeral(),
            )
            return

        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PlaylistCog(bot))