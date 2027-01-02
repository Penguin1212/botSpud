import asyncio
import datetime as dt
import ipaddress
import logging
import os
import re
import time
from urllib.parse import urlparse

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger("mediabot.ai")

DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful, concise assistant inside a Discord server. "
    "Keep answers clear and brief unless the user asks for detail."
)
MAX_DISCORD_MSG = 1950
USER_COOLDOWN_SECONDS = 5.0
AUTO_RECONNECT_COOLDOWN_SECONDS = 15.0
SAFE_MENTIONS = discord.AllowedMentions.none()

# Local/private ranges only (prevents pointing the bot at external cloud AI APIs)
LOCAL_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _normalize_base_url(raw_url: str) -> str:
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    if parsed.path in ("", "/"):
        cleaned = f"{cleaned}/v1"
    return cleaned


def _is_local_ip(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in network for network in LOCAL_NETWORKS)


async def _validate_local_endpoint(base_url: str) -> tuple[bool, str | None]:
    if not base_url:
        return False, "AI_BASE_URL is missing or invalid (must start with http:// or https://)."

    parsed = urlparse(base_url)
    host = parsed.hostname
    if not host:
        return False, "AI_BASE_URL has no hostname or IP address."

    # Literal IP check
    try:
        if _is_local_ip(host):
            if host in ("127.0.0.1", "::1"):
                log.warning(
                    "AI_BASE_URL uses loopback (%s). Inside Docker, that points to the bot "
                    "container itself — use your LLM host's LAN IP or Docker service name instead.",
                    host,
                )
            return True, None
        return False, f"Blocked non-local IP '{host}'. Only private/LAN addresses are allowed."
    except ValueError:
        pass

    # Hostname / Docker service name check (resolve and verify every returned IP)
    if host.lower() == "localhost":
        log.warning(
            "AI_BASE_URL uses 'localhost'. Inside Docker, use your LLM host's LAN IP or Docker service name."
        )
        return True, None

    try:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except OSError as exc:
        return False, f"Could not resolve hostname '{host}': {exc}"

    resolved_ips = {info[4][0] for info in infos if info and info[4]}
    if not resolved_ips:
        return False, f"Hostname '{host}' did not resolve to any IP address."

    for raw_ip in resolved_ips:
        if not _is_local_ip(raw_ip):
            return False, (
                f"Blocked non-local host '{host}' (resolved to {raw_ip}). "
                "Only private/LAN addresses are allowed."
            )

    return True, None


def _split_message(text: str, limit: int = MAX_DISCORD_MSG) -> list[str]:
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at == -1:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at == -1:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


def _strip_thinking_tags(text: str) -> str:
    if "<think>" in text and "</think>" in text:
        return re.sub(r"<think>.*?</think>\s*", "", text, flags=re.DOTALL).strip()
    return text.strip()


@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
class AICog(commands.GroupCog, group_name="ai"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.base_url = _normalize_base_url(os.getenv("AI_BASE_URL", ""))
        self.configured_model = os.getenv("AI_MODEL", "").strip()
        self.api_key = os.getenv("AI_API_KEY", "").strip()
        self.timeout_seconds = max(10, int(os.getenv("AI_TIMEOUT_SECONDS", "120")))
        self.max_tokens = max(64, int(os.getenv("AI_MAX_TOKENS", "512")))
        self.system_prompt = os.getenv("AI_SYSTEM_PROMPT", "").strip() or DEFAULT_SYSTEM_PROMPT

        # Live connection state read by /config get and /ai status
        self.connected = False
        self.active_model: str | None = None
        self.last_error: str | None = None
        self.last_latency_ms: int | None = None
        self.last_checked_at: dt.datetime | None = None

        self._check_lock = asyncio.Lock()
        self._inference_semaphore = asyncio.Semaphore(1)
        self._user_cooldowns: dict[int, float] = {}
        self._last_auto_reconnect = 0.0
        self._fallback_session: aiohttp.ClientSession | None = None
        self._startup_task: asyncio.Task[None] | None = None

    async def cog_load(self) -> None:
        self._startup_task = asyncio.create_task(self._initial_connection_check())

    async def cog_unload(self) -> None:
        if self._startup_task and not self._startup_task.done():
            self._startup_task.cancel()
        if self._fallback_session and not self._fallback_session.closed:
            await self._fallback_session.close()

    async def _initial_connection_check(self) -> None:
        await self.bot.wait_until_ready()
        await self.check_connection()

    async def _get_session(self) -> aiohttp.ClientSession:
        shared = getattr(self.bot, "http_session", None)
        if isinstance(shared, aiohttp.ClientSession) and not shared.closed:
            return shared
        if self._fallback_session is None or self._fallback_session.closed:
            self._fallback_session = aiohttp.ClientSession()
        return self._fallback_session

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def check_connection(self) -> bool:
        async with self._check_lock:
            self.last_checked_at = dt.datetime.now(dt.timezone.utc)
            is_local, error = await _validate_local_endpoint(self.base_url)
            if not is_local:
                self.connected = False
                self.active_model = None
                self.last_latency_ms = None
                self.last_error = error
                log.warning("AI connection check failed: %s", error)
                return False

            session = await self._get_session()
            timeout = aiohttp.ClientTimeout(total=10)
            started = time.monotonic()

            try:
                async with session.get(
                    f"{self.base_url}/models",
                    headers=self._headers(),
                    timeout=timeout,
                ) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:200]
                        raise aiohttp.ClientError(f"HTTP {resp.status}: {body}")
                    payload = await resp.json()
            except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as exc:
                self.connected = False
                self.active_model = None
                self.last_latency_ms = None
                self.last_error = f"Could not reach {self.base_url}/models ({exc})"
                log.warning("AI connection failed: %s", self.last_error)
                return False

            latency_ms = int((time.monotonic() - started) * 1000)
            raw_models = payload.get("data", []) if isinstance(payload, dict) else []
            available_models = [
                m["id"]
                for m in raw_models
                if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
            ]

            if self.configured_model:
                if available_models and self.configured_model not in available_models:
                    sample = ", ".join(available_models[:5])
                    self.connected = False
                    self.active_model = None
                    self.last_latency_ms = latency_ms
                    self.last_error = (
                        f"Configured model '{self.configured_model}' not found "
                        f"(available: {sample})"
                    )
                    log.warning("AI endpoint reachable, but %s", self.last_error)
                    return False
                selected_model = self.configured_model
            elif available_models:
                selected_model = available_models[0]
                log.info("AI_MODEL not set — auto-selected model: %s", selected_model)
            else:
                self.connected = False
                self.active_model = None
                self.last_latency_ms = latency_ms
                self.last_error = "Connected to endpoint, but no models are available."
                log.warning("AI endpoint reachable, but %s", self.last_error)
                return False

            self.connected = True
            self.active_model = selected_model
            self.last_latency_ms = latency_ms
            self.last_error = None
            log.info(
                "AI connected successfully: %s | model=%s | latency=%dms",
                self.base_url,
                self.active_model,
                latency_ms,
            )
            return True

    async def _generate_reply(self, prompt: str) -> str:
        if not self.active_model:
            raise RuntimeError("No active AI model configured.")

        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        body = {
            "model": self.active_model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": self.max_tokens,
            "stream": False,
        }

        async with session.post(
            f"{self.base_url}/chat/completions",
            headers=self._headers(),
            json=body,
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                err_text = (await resp.text())[:300]
                raise aiohttp.ClientError(f"HTTP {resp.status}: {err_text}")
            data = await resp.json()

        choices = data.get("choices", []) if isinstance(data, dict) else []
        if not choices or not isinstance(choices[0], dict):
            raise ValueError("LLM returned no choices.")

        message_obj = choices[0].get("message") or {}
        content = message_obj.get("content", "")
        cleaned = _strip_thinking_tags(content if isinstance(content, str) else "")
        return cleaned

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.bot.user is None or message.guild is None:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return

        # Require an explicit @Bot tag in the message content (ignores accidental reply-pings)
        bot_id = self.bot.user.id
        mention_pattern = rf"<@!?{bot_id}>"
        if not re.search(mention_pattern, message.content):
            return

        prompt = re.sub(mention_pattern, "", message.content).strip()
        if not prompt:
            await message.reply(
                "Mention me with a message after my name so I know what to answer.",
                mention_author=False,
                allowed_mentions=SAFE_MENTIONS,
            )
            return

        now = time.monotonic()
        last_used = self._user_cooldowns.get(message.author.id, 0.0)
        if now - last_used < USER_COOLDOWN_SECONDS:
            return
        self._user_cooldowns[message.author.id] = now

        if not self.connected:
            if now - self._last_auto_reconnect > AUTO_RECONNECT_COOLDOWN_SECONDS:
                self._last_auto_reconnect = now
                await self.check_connection()
            if not self.connected:
                await message.reply(
                    "My local AI backend is currently unreachable. Try again once it's online.",
                    mention_author=False,
                    allowed_mentions=SAFE_MENTIONS,
                )
                return

        async with message.channel.typing():
            async with self._inference_semaphore:
                try:
                    reply_text = await self._generate_reply(prompt)
                except asyncio.TimeoutError:
                    log.warning("AI request timed out after %ss.", self.timeout_seconds)
                    await message.reply(
                        f"The local AI took longer than `{self.timeout_seconds}s` to reply.",
                        mention_author=False,
                        allowed_mentions=SAFE_MENTIONS,
                    )
                    return
                except (aiohttp.ClientError, ValueError, RuntimeError) as exc:
                    self.connected = False
                    self.last_error = str(exc)
                    log.warning("AI generation failed: %s", exc)
                    await message.reply(
                        "I ran into an error talking to the local AI backend.",
                        mention_author=False,
                        allowed_mentions=SAFE_MENTIONS,
                    )
                    return

        if not reply_text:
            await message.reply(
                "The local AI returned an empty response (if using a reasoning model, try raising `AI_MAX_TOKENS`).",
                mention_author=False,
                allowed_mentions=SAFE_MENTIONS,
            )
            return

        chunks = _split_message(reply_text)
        await message.reply(chunks[0], mention_author=False, allowed_mentions=SAFE_MENTIONS)
        for chunk in chunks[1:]:
            await message.channel.send(chunk, allowed_mentions=SAFE_MENTIONS)

    @app_commands.command(name="status", description="Test the local AI connection and show active model details.")
    @app_commands.checks.has_permissions(administrator=True)
    async def ai_status(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        ok = await self.check_connection()

        status_text = "🟢 `Connected`" if ok else "🔴 `Disconnected`"
        model_text = f"`{self.active_model}`" if self.active_model else "`None`"
        endpoint_text = f"`{self.base_url}`" if self.base_url else "`Not set`"
        latency_text = f"`{self.last_latency_ms}ms`" if self.last_latency_ms is not None else "`—`"

        lines = [
            f"> **Status:** {status_text}",
            f"> **Endpoint:** {endpoint_text}",
            f"> **Model:** {model_text}",
            f"> **Latency:** {latency_text}",
        ]
        if self.last_error:
            lines.append(f"> **Last Error:** `{self.last_error[:150]}`")

        embed = discord.Embed(
            title="🤖 Local AI Status",
            description="\n".join(lines),
            color=0x57F287 if ok else 0xED4245,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AICog(bot))