import logging
import os

import aiohttp
import discord
from discord.ext import commands
from dotenv import load_dotenv
from bot.config_store import is_ai_enabled, is_media_enabled

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

log = logging.getLogger("mediabot")

BASE_EXTENSIONS = (
    "bot.cogs.music",
    "bot.cogs.config",
    "bot.cogs.playlist",
)

MEDIA_EXTENSIONS = (
    "bot.cogs.media",
)

AI_EXTENSIONS = (
    "bot.cogs.ai",
)

class MediaBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.http_session: aiohttp.ClientSession | None = None

    async def setup_hook(self) -> None:
        timeout = aiohttp.ClientTimeout(total=15)
        self.http_session = aiohttp.ClientSession(timeout=timeout)
        
        media_enabled = is_media_enabled()
        ai_enabled = is_ai_enabled()

        EXTENSIONS = (
            BASE_EXTENSIONS
            + (MEDIA_EXTENSIONS if media_enabled else ())
            + (AI_EXTENSIONS if ai_enabled else ())
        )

        for ext in EXTENSIONS:
            await self.load_extension(ext)
            log.info("Loaded extension: %s", ext)

        if not media_enabled:
            log.info("RUNNING IN MUSIC ONLY MODE!")
        if not ai_enabled:
            log.info("AI FEATURES DISABLED")

        dev_guild_id = os.getenv("DEV_GUILD_ID", "").strip()
        if dev_guild_id:
            guild = discord.Object(id=int(dev_guild_id))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d slash commands to dev guild %s", len(synced), dev_guild_id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d global slash commands", len(synced))

    async def close(self) -> None:
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (id=%s)", self.user, self.user.id if self.user else "?")


def main() -> None:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set in environment or .env")
    bot = MediaBot()
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()