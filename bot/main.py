import asyncio
import logging
import signal
import sys

for stream in (sys.stdout, sys.stderr):
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure:
        reconfigure(encoding="utf-8", errors="backslashreplace")

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import ErrorEvent

from bot.config import Config
from bot.database.db import Database
from bot.handlers import setup_routers
from bot.middlewares.user import UserMiddleware
from bot.middlewares.subscription import SubscriptionMiddleware
from bot.userbot.manager import UserbotManager
from bot.services.account_issuer import AccountIssuerService
from bot.services.contest_monitor import ContestMonitorService
from bot.services.contest_scheduler import ContestSchedulerService
from bot.storage import prepare_storage

logger = logging.getLogger(__name__)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )

    config = Config()
    config.validate()

    migrated = prepare_storage(
        config.DATABASE_PATH,
        config.SESSIONS_PATH,
        config.BACKUPS_PATH,
    )
    if migrated:
        logger.info("Legacy database migrated to %s", config.DATABASE_PATH)

    db = Database(config.DATABASE_PATH)
    await db.init()
    logger.info("Database initialised at %s", config.DATABASE_PATH)

    bot = Bot(
        token=config.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    dp = Dispatcher()

    issuer = AccountIssuerService(bot, db, config)
    monitor = ContestMonitorService(db, issuer, config)
    userbot = UserbotManager(config)
    scheduler = ContestSchedulerService(bot, db, config, userbot)

    dp["db"] = db
    dp["config"] = config
    dp["manager"] = userbot
    dp["issuer"] = issuer
    dp["monitor"] = monitor
    dp["scheduler"] = scheduler

    # These middlewares need Message/CallbackQuery objects, not the outer
    # Update wrapper, so they must be registered on the matching observers.
    dp.message.middleware(UserMiddleware())
    dp.callback_query.middleware(UserMiddleware())
    dp.message.middleware(SubscriptionMiddleware())
    dp.callback_query.middleware(SubscriptionMiddleware())
    setup_routers(dp)

    # Global error handler — logs every unhandled exception and answers pending callbacks
    @dp.error()
    async def _error_handler(event: ErrorEvent) -> bool:
        exc = event.exception
        logger.error(
            "Unhandled error in update %s: %s",
            event.update,
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        cbq = getattr(event.update, "callback_query", None)
        if cbq:
            try:
                await cbq.answer("⚠️ Произошла ошибка")
            except Exception:
                pass
        return True

    try:
        await asyncio.wait_for(userbot.start(monitor), timeout=30)
    except asyncio.TimeoutError:
        logger.warning("Userbot connection timed out — bot starts without userbot")
        await userbot.stop()
    except Exception as exc:
        logger.warning("Userbot failed to start: %s — bot starts without userbot", exc)
        await userbot.stop()
    scheduler.start()
    logger.info("Bot starting — admins: %s", config.ADMIN_IDS)

    # SIGTERM / SIGINT → cancel current task → finally block runs → clean shutdown
    loop = asyncio.get_running_loop()
    current_task = asyncio.current_task()

    def _on_signal() -> None:
        logger.info("Shutdown signal received, stopping...")
        if current_task and not current_task.done():
            current_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except (NotImplementedError, ValueError, OSError):
            pass  # Windows doesn't support add_signal_handler

    try:
        # Ensure long polling is active without discarding messages that arrived
        # while the bot was briefly offline.
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except asyncio.CancelledError:
        logger.info("Polling cancelled, shutting down...")
    finally:
        await scheduler.stop()
        await userbot.stop()
        await db.close()
        await bot.session.close()
        logger.info("Shutdown complete")


if __name__ == "__main__":
    asyncio.run(main())
