import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

_BASE = Path(__file__).resolve().parent.parent


def _admin_ids() -> list[int]:
    raw = os.getenv("ADMIN_IDS", "")
    result = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            result.append(int(part))
    return result


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw or default)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be at least {minimum}")
    return value


class Config:
    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
    ADMIN_IDS: list[int] = _admin_ids()

    DATABASE_PATH: str = os.getenv("DATABASE_PATH", str(_BASE / "data" / "bot.db"))
    SESSIONS_PATH: str = os.getenv("SESSIONS_PATH", str(_BASE / "data" / "sessions"))

    USERBOT_API_ID: int = _env_int("USERBOT_API_ID", 0)
    USERBOT_API_HASH: str = os.getenv("USERBOT_API_HASH", "")
    USERBOT_SESSION: str = os.getenv("USERBOT_SESSION", "")

    INVITE_THRESHOLD: int = _env_int("INVITE_THRESHOLD", 10, minimum=1)
    CHANNEL_ID: str = os.getenv("CHANNEL_ID", "")
    CHANNEL_USERNAME: str = os.getenv("CHANNEL_USERNAME", "").strip().lstrip("@")

    CRYPTO_BOT_TOKEN: str = os.getenv("CRYPTO_BOT_TOKEN", "")
    ACCOUNT_PRICE_USDT: str = os.getenv("ACCOUNT_PRICE_USDT", "0.5")

    def validate(self) -> None:
        if not self.BOT_TOKEN:
            raise RuntimeError("BOT_TOKEN is not set in .env")
        if bool(self.USERBOT_API_ID) != bool(self.USERBOT_API_HASH):
            raise RuntimeError(
                "USERBOT_API_ID and USERBOT_API_HASH must be configured together"
            )
        try:
            price = Decimal(self.ACCOUNT_PRICE_USDT)
        except InvalidOperation as exc:
            raise RuntimeError("ACCOUNT_PRICE_USDT must be a valid number") from exc
        if price <= 0:
            raise RuntimeError("ACCOUNT_PRICE_USDT must be greater than zero")
