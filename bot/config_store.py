import json
import os
from pathlib import Path
from typing import Any
import logging

CONFIG_PATH = Path(os.getenv("BOT_CONFIG_PATH", "/app/data/config.json"))

log = logging.getLogger("mediabot")

DEFAULTS: dict[str, Any] = {
    "seerr_request_channel_id": int(os.getenv("SEERR_REQUEST_CHANNEL_ID", "0")),
    "seerr_poll_seconds": int(os.getenv("SEERR_POLL_SECONDS", "60")),
    "default_upcoming_days": 7,
    "allow_4k_requests": True,
    "idle_timeout_seconds": 180,
    "leave_if_empty": True,
    "max_queue_size": 50,
    "default_volume": 100,
    "ephemeral_responses": True,
    "keep_player_at_bottom": True,
}


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        save_config(DEFAULTS)
        return dict(DEFAULTS)
    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return {**DEFAULTS, **data}
    except (json.JSONDecodeError, OSError):
        return dict(DEFAULTS)


def save_config(data: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def get_setting(key: str, fallback: Any = None) -> Any:
    return load_config().get(key, DEFAULTS.get(key, fallback))


def set_setting(key: str, value: Any) -> dict[str, Any]:
    data = load_config()
    data[key] = value
    save_config(data)
    return data

_FALSY_VALUES = {"0", "false", "no", "off"}
def is_media_enabled() -> bool:
    """Return False when MEDIA_ENABLED is set to false/0/no/off (defaults to True)."""
    raw = os.getenv("MEDIA_ENABLED", "true").strip().lower()
    log.info(f"MEDIA_ENABLED='{raw}' - setting can be changed in .env file")
    return raw not in _FALSY_VALUES

def is_ai_enabled() -> bool:
    return os.getenv("AI_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")