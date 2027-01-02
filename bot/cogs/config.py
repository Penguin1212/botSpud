import discord
from discord import app_commands
from discord.ext import commands

from bot.config_store import load_config, set_setting, is_media_enabled, is_ai_enabled

MEDIA_CONFIG_COMMANDS = (
    "request-channel",
    "poll-interval",
    "allow-4k",
    "upcoming-days",
)


@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
class ConfigCog(commands.GroupCog, group_name="config"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        if not is_media_enabled() and self.app_command is not None:
            for cmd_name in MEDIA_CONFIG_COMMANDS:
                self.app_command.remove_command(cmd_name)

    @app_commands.command(name="get", description="Show the current bot configuration.")
    @app_commands.checks.has_permissions(administrator=True)
    async def view_config(self, interaction: discord.Interaction) -> None:
        cfg = load_config()
        media_enabled = is_media_enabled()
        ai_enabled = is_ai_enabled()
        sections: list[str] = []

        if media_enabled:
            channel_id = cfg.get("seerr_request_channel_id", 0)
            channel_text = f"<#{channel_id}>" if channel_id else "`Not set`"
            poll_s = cfg.get("seerr_poll_seconds", 60)
            upcoming_days = cfg.get("default_upcoming_days", 7)
            allow_4k = cfg.get("allow_4k_requests", True)
            four_k_text = f"`{allow_4k}`"

            sections.append(
                "### 🎬 Media & Requests\n"
                f"> **Notification Channel:** {channel_text}\n"
                f"> **Poll Interval:** `{poll_s}s`\n"
                f"> **Default `/upcoming` Range:** `{upcoming_days} days`\n"
                f"> **4K Requests:** `{four_k_text}`"
            )

        idle_s = cfg.get("idle_timeout_seconds", 180)
        leave_empty = cfg.get("leave_if_empty", True)
        max_queue = cfg.get("max_queue_size", 50)
        default_vol = cfg.get("default_volume", 100)
        ephemeral_resp = cfg.get("ephemeral_responses", True)
        keep_bottom = cfg.get("keep_player_at_bottom", True)

        sections.append(
            "### 🎵 Voice & Playback\n"
            f"> **Idle Disconnect:** `{idle_s}s`\n"
            f"> **Leave When Empty:** `{leave_empty}`\n"
            f"> **Queue Limit:** `{max_queue}`\n"
            f"> **Default Volume:** `{default_vol}%`"
        )
        sections.append(
            "### 💬 Chat & Display\n"
            f"> **Private Command Responses:** `{ephemeral_resp}`\n"
            f"> **Keep Player at Bottom:** `{keep_bottom}`"
        )

        if ai_enabled:
            ai_cog = self.bot.get_cog("AICog")
            if ai_cog is not None:
                status_text = "`Connected`" if ai_cog.connected else "`Disconnected`"
                if ai_cog.active_model:
                    model_text = f"`{ai_cog.active_model}`"
                elif ai_cog.configured_model:
                    model_text = f"`{ai_cog.configured_model}` *(unverified)*"
                else:
                    model_text = "`Not set`"
                endpoint_text = f"`{ai_cog.base_url}`" if ai_cog.base_url else "`Not set`"
                ai_lines = [
                    "### 🤖 Local AI",
                    f"> **Status:** {status_text}",
                    f"> **Model:** {model_text}",
                    f"> **Endpoint:** {endpoint_text}",
                ]
                if not ai_cog.connected and ai_cog.last_error:
                    ai_lines.append(f"> **Issue:** `{ai_cog.last_error[:120]}`")
                sections.append("\n".join(ai_lines))
            else:
                sections.append(
                    "### 🤖 Local AI\n"
                    "> **Status:** `Enabled (cog not loaded)`"
                )
        else:
            sections.append(
                "### 🤖 Local AI\n"
                "> **Status:** `Disabled`"
            )

        embed = discord.Embed(
            title="⚙️ Server Configuration",
            description="\n\n".join(sections),
            color=0x5865F2,
        )

        if self.bot.user and self.bot.user.display_avatar:
            embed.set_thumbnail(url=self.bot.user.display_avatar.url)

        guild_name = interaction.guild.name if interaction.guild else "Server"
        if not media_enabled and not ai_enabled:
            mode_note = " • Music-only mode"
        elif not media_enabled:
            mode_note = " • Media disabled"
        else:
            mode_note = ""
        embed.set_footer(text=f"{guild_name} • Use /config <setting> to update{mode_note}")

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="request-channel", description="Set the channel for Seerr request notifications.")
    @app_commands.checks.has_permissions(administrator=True)
    async def set_request_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        set_setting("seerr_request_channel_id", channel.id)

        # Apply live to MediaCog if loaded
        media_cog = self.bot.get_cog("MediaCog")
        if media_cog is not None:
            media_cog.request_channel_id = channel.id
            if not media_cog.poll_seerr_requests.is_running():
                media_cog.poll_seerr_requests.start()

        await interaction.response.send_message(
            f"Seerr request notifications will now post in {channel.mention}.",
            ephemeral=True,
        )

    @app_commands.command(name="poll-interval", description="Set how often (in seconds) to poll Seerr for new requests.")
    @app_commands.checks.has_permissions(administrator=True)
    async def set_poll_interval(
        self,
        interaction: discord.Interaction,
        seconds: app_commands.Range[int, 15, 3600],
    ) -> None:
        set_setting("seerr_poll_seconds", seconds)

        media_cog = self.bot.get_cog("MediaCog")
        if media_cog is not None:
            media_cog.poll_seerr_requests.change_interval(seconds=seconds)

        await interaction.response.send_message(
            f"Seerr poll interval updated to **{seconds} seconds**.",
            ephemeral=True,
        )

    @app_commands.command(name="allow-4k", description="Enable or disable 4K requests in /request.")
    @app_commands.checks.has_permissions(administrator=True)
    async def set_allow_4k(self, interaction: discord.Interaction, enabled: bool) -> None:
        set_setting("allow_4k_requests", enabled)
        state = "enabled" if enabled else "disabled"
        await interaction.response.send_message(f"4K requests are now **{state}**.", ephemeral=True)

    @app_commands.command(name="upcoming-days", description="Set the default day range for /upcoming.")
    @app_commands.checks.has_permissions(administrator=True)
    async def set_upcoming_days(
        self,
        interaction: discord.Interaction,
        days: app_commands.Range[int, 1, 30],
    ) -> None:
        set_setting("default_upcoming_days", days)
        await interaction.response.send_message(
            f"Default `/upcoming` range updated to **{days} days**.",
            ephemeral=True,
        )

    @app_commands.command(name="idle-timeout", description="Seconds to stay in a voice channel while idle before leaving (0 to stay).",)
    @app_commands.checks.has_permissions(administrator=True)
    async def set_idle_timeout(
        self,
        interaction: discord.Interaction,
        seconds: app_commands.Range[int, 0, 3600],
    ) -> None:
        set_setting("idle_timeout_seconds", seconds)
        if seconds == 0:
            msg = "Idle auto-disconnect is now **disabled**."
        else:
            msg = f"Bot will now leave idle voice channels after **{seconds} seconds**."
        await interaction.response.send_message(msg, ephemeral=True)

    @app_commands.command(name="leave-if-empty", description="Leave the voice channel when no listeners remain.",)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(enabled=[app_commands.Choice(name="Yes", value=1), app_commands.Choice(name="No", value=0),])
    async def set_leave_if_empty(
        self,
        interaction: discord.Interaction,
        enabled: app_commands.Choice[int],
    ) -> None:
        value = bool(enabled.value)
        set_setting("leave_if_empty", value)
        await interaction.response.send_message(
            f"Leave when no listeners remain: **{'Yes' if value else 'No'}**.",
            ephemeral=True,
        )

    @app_commands.command(name="queue-limit", description="Max songs allowed in the queue (0 for unlimited).",)
    @app_commands.checks.has_permissions(administrator=True)
    async def set_queue_limit(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 0, None],
    ) -> None:
        set_setting("max_queue_size", limit)
        if limit == 0:
            msg = "Song queue limit is now **unlimited**."
        else:
            msg = f"Song queue limit updated to **{limit} songs**."
        await interaction.response.send_message(msg, ephemeral=True)

    @app_commands.command(name="default-volume", description="Default playback volume percentage (1-100).",)
    @app_commands.checks.has_permissions(administrator=True)
    async def set_default_volume(
        self,
        interaction: discord.Interaction,
        percent: app_commands.Range[int, 1, 100],
    ) -> None:
        set_setting("default_volume", percent)
        await interaction.response.send_message(
            f"Default playback volume updated to **{percent}%** (applies to newly started tracks).",
            ephemeral=True,
        )

    @app_commands.command(name="private-responses", description="Hide command thinking and replies from others (Yes) or show them publicly (No).",)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(enabled=[app_commands.Choice(name="Yes", value=1), app_commands.Choice(name="No", value=0),])
    async def set_private_responses(
        self,
        interaction: discord.Interaction,
        enabled: app_commands.Choice[int],
    ) -> None:
        value = bool(enabled.value)
        set_setting("ephemeral_responses", value)
        state = (
            "private (only visible to the caller)"
            if value
            else "public (visible to everyone)"
        )
        await interaction.response.send_message(
            f"Command thinking & replies are now **{state}**.",
            ephemeral=True,
        )

    @app_commands.command(name="keep-player-bottom", description="Keep the music player box pinned to the bottom of chat (Yes) or leave it inline (No).",)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(enabled=[app_commands.Choice(name="Yes", value=1), app_commands.Choice(name="No", value=0),])
    async def set_keep_player_bottom(
        self,
        interaction: discord.Interaction,
        enabled: app_commands.Choice[int],
    ) -> None:
        value = bool(enabled.value)
        set_setting("keep_player_at_bottom", value)
        state = (
            "Yes (player box moves to stay at the bottom of chat)"
            if value
            else "No (player box stays inline and updates in place)"
        )
        await interaction.response.send_message(
            f"Keep music player at the bottom of chat: **{state}**.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ConfigCog(bot))