import asyncio

from bot.config import Config
from bot.main import main
from bot.storage import acquire_instance_lock, release_instance_lock

if __name__ == "__main__":
    config = Config()
    if not acquire_instance_lock(config.DATABASE_PATH):
        raise SystemExit("Another bot instance is already running")
    try:
        asyncio.run(main())
    finally:
        release_instance_lock()
