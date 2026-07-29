import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

_BASE = Path(__file__).resolve().parent.parent


def _absolute_path(value: str | None, default: Path) -> str:
    path = Path(value).expanduser() if value else default
    if not path.is_absolute():
        path = _BASE / path
    return str(path.resolve())


def _admin_ids() -> list[int]:
    raw = os.getenv("ADMIN_IDS", "")
    result = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            result.append(int(part))
    return result


def _session_value(name: str) -> str:
    value = os.getenv(name, "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    if value.startswith(f"{name}="):
        value = value.split("=", 1)[1].strip()
    return value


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

    DATA_PATH: str = _absolute_path(
        os.getenv("PERSISTENT_DATA_DIR") or os.getenv("DATA_DIR"),
        _BASE / "data",
    )
    DATABASE_PATH: str = _absolute_path(
        os.getenv("DATABASE_PATH"), Path(DATA_PATH) / "bot.db"
    )
    SESSIONS_PATH: str = _absolute_path(
        os.getenv("SESSIONS_PATH"), Path(DATA_PATH) / "sessions"
    )
    BACKUPS_PATH: str = _absolute_path(
        os.getenv("BACKUPS_PATH"), Path(DATA_PATH) / "backups"
    )

    USERBOT_API_ID: int = _env_int("USERBOT_API_ID", 0)
    USERBOT_API_HASH: str = os.getenv("USERBOT_API_HASH", "")
    USERBOT_SESSION: str = _session_value("USERBOT_SESSION")
    MONITOR_USERBOT_SESSION: str = _session_value("MONITOR_USERBOT_SESSION")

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
        if not price.is_finite() or price <= 0:
            raise RuntimeError(
                "ACCOUNT_PRICE_USDT must be a finite number greater than zero"
            )
        if self.CHANNEL_ID:
            channel_id = self.CHANNEL_ID.strip()
            if (
                not channel_id.startswith("-100")
                or not channel_id[1:].isdigit()
                or len(channel_id) < 8
            ):
                raise RuntimeError(
                    "CHANNEL_ID must be a Telegram supergroup/channel ID, "
                    "for example -1001234567890"
                )
