import asyncio
import html
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Optional
from datetime import timezone, timedelta

if TYPE_CHECKING:
    from aiogram import Bot
    from bot.database.db import Database
    from bot.config import Config
    from bot.userbot.manager import UserbotManager

from bot.keyboards.inline import warmup_bot_kb, back_to_menu_kb
from bot.constants import (
    E_CROSS,
    E_LOADING,
    EMOJI_CONFETTI,
    E_LINK,
    EMOJI_TROPHY,
)

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV = timezone(timedelta(hours=3))

TIER_10_TEXT = "🎉 <b>1 аккаунт</b>"
TIER_20_TEXT = "🎉 <b>1 аккаунт + промокод @feAutoSenderbot</b>"
TIER_30_TEXT = "🎉 <b>2 аккаунта + промокод @feAutoSenderbot</b>"


class ContestSchedulerService:
    def __init__(self, bot: "Bot", db: "Database", config: "Config", manager: "UserbotManager") -> None:
        self._bot = bot
        self._db = db
        self._config = config
        self._manager = manager
        self._task: Optional[asyncio.Task] = None
        self._last_launch_date: Optional[str] = None
        self._last_close_date: Optional[str] = None
        self._reward_lock = asyncio.Lock()

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        logger.info("ContestSchedulerService started")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("ContestSchedulerService stopped")

    async def close_contest(self, contest_id: int) -> bool:
        contest = await self._db.get_contest(contest_id)
        if not contest or contest.status not in {"active", "reward_pending"}:
            return False
        return await self._close_one(contest)

    async def _loop(self) -> None:
        self._last_launch_date = await self._db.get_setting("scheduler_last_launch_date", "")
        self._last_close_date = await self._db.get_setting("scheduler_last_close_date", "")
        while True:
            await asyncio.sleep(60)
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("ContestScheduler tick error")

    async def _tick(self) -> None:
        now = datetime.now(KYIV)
        today = now.strftime("%Y-%m-%d")

        # Sync from DB every tick so admin time/date changes take effect without restart
        self._last_launch_date = await self._db.get_setting("scheduler_last_launch_date", "")
        self._last_close_date = await self._db.get_setting("scheduler_last_close_date", "")

        start_str = await self._db.get_setting("contest_start_time", "")
        end_str = await self._db.get_setting("contest_end_time", "")

        if start_str and self._should_fire(now, start_str, today, "launch"):
            self._last_launch_date = today
            await self._db.set_setting("scheduler_last_launch_date", today)
            await self._launch_all_pending()

        if end_str and self._should_fire(now, end_str, today, "close"):
            self._last_close_date = today
            await self._db.set_setting("scheduler_last_close_date", today)
            await self._close_all_active()

        await self._retry_pending_rewards()

    def _should_fire(self, now: datetime, time_str: str, today: str, key: str) -> bool:
        try:
            h, m = (int(x) for x in time_str.split(":"))
        except Exception:
            return False
        last = self._last_launch_date if key == "launch" else self._last_close_date
        if last == today:
            return False
        # Fire only within 2 minutes of the scheduled time — no catch-up on late restarts
        now_total = now.hour * 60 + now.minute
        scheduled_total = h * 60 + m
        return 0 <= now_total - scheduled_total <= 1

    async def _notify_admins(self, text: str) -> None:
        for admin_id in self._config.ADMIN_IDS:
            try:
                await self._bot.send_message(admin_id, text, parse_mode="HTML")
            except Exception:
                pass

    async def _check_low_stock(self) -> None:
        acc_count = await self._db.get_free_accounts_count()
        try:
            acc_threshold = int(await self._db.get_setting("account_low_stock_alert", "3"))
        except ValueError:
            acc_threshold = 3
        if acc_count <= acc_threshold:
            await self._notify_admins(
                f"⚠️ <b>Аккаунты заканчиваются!</b>\n"
                f"Осталось свободных: <b>{acc_count}</b>\n"
                "Добавьте аккаунты через /admin → 📦 Аккаунты"
            )

        promo_count = await self._db.get_free_promo_count()
        try:
            promo_threshold = int(await self._db.get_setting("promo_low_stock_alert", "5"))
        except ValueError:
            promo_threshold = 5
        if promo_count <= promo_threshold:
            await self._notify_admins(
                f"⚠️ <b>Промокоды заканчиваются!</b>\n"
                f"Осталось свободных: <b>{promo_count}</b>\n"
                "Добавьте промокоды через /admin → 🎟 Промокоды"
            )

    async def _get_username_text(self, tg_id: int) -> str:
        user = await self._db.get_user_by_tg_id(tg_id)
        if user is None:
            try:
                chat = await self._bot.get_chat(tg_id)
                user, _ = await self._db.get_or_create_user(
                    tg_id=tg_id,
                    username=getattr(chat, "username", None),
                    first_name=getattr(chat, "first_name", None),
                )
            except Exception as exc:
                logger.warning("Cannot resolve contest owner %s: %s", tg_id, exc)
        if user:
            if user.username:
                return f"@{user.username}"
            if user.first_name:
                return user.first_name
        return str(tg_id)

    # ── Launch pending contests ────────────────────────────────────────────

    async def _launch_all_pending(self) -> None:
        pending = await self._db.get_pending_contests()
        if not pending:
            logger.info("Scheduler: no pending contests to launch")
            return

        logger.info("Scheduler: launching %d pending contests", len(pending))

        for contest in pending:
            try:
                await self._launch_one(contest)
            except Exception:
                logger.exception("Scheduler: failed to launch contest #%d", contest.id)
            await asyncio.sleep(5)

    async def _launch_one(self, contest) -> None:
        try:
            await self._bot.send_message(
                contest.owner_tg_id,
                f"{E_LOADING} <b>Запускаем твой конкурс...</b>\n\nЖди — это займёт ~1 минуту 🔄",
                parse_mode="HTML",
            )
        except Exception:
            pass

        if not self._manager.is_connected:
            logger.warning("Scheduler: userbot not connected, skipping contest #%d", contest.id)
            return

        username_text = await self._get_username_text(contest.owner_tg_id)

        link = await self._manager.create_piarflow_contest(
            contest_id=contest.id,
            participant_number=contest.participant_number,
            username_text=username_text,
            db=self._db,
            status_message=None,
        )

        if link:
            try:
                await self._bot.send_message(
                    contest.owner_tg_id,
                    f"{EMOJI_CONFETTI} <b>Конкурс запущен!</b>\n\n"
                    f"{E_LINK} <b>Твоя ссылка:</b>\n<a href=\"{link}\">{link}</a>\n\n"
                    f"Скидывай ссылку друзьям и собирай участников! 💪",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            logger.info("Scheduler: contest #%d launched, link=%s", contest.id, link)
        else:
            logger.error("Scheduler: PiarFlowBot failed for contest #%d", contest.id)

    # ── Close active contests + issue rewards ─────────────────────────────

    async def _close_all_active(self) -> None:
        active = await self._db.get_active_contests()
        if not active:
            logger.info("Scheduler: no active contests to close")
            return

        logger.info("Scheduler: closing %d active contests", len(active))

        for contest in active:
            try:
                await self._close_one(contest)
            except Exception:
                logger.exception("Scheduler: failed to close contest #%d", contest.id)
            await asyncio.sleep(1)

    async def _close_one(self, contest) -> bool:
        async with self._reward_lock:
            # The monitor may update the counter after a caller loaded this
            # object. Always close using the latest persisted value.
            contest = await self._db.get_contest(contest.id)
            if not contest or contest.status not in {"active", "reward_pending"}:
                return False
            await self._close_one_locked(contest)
            return True

    async def _close_one_locked(self, contest) -> None:
        count = max(0, contest.invite_count - contest.invite_count_offset)
        tier = 30 if count >= 30 else (20 if count >= 20 else (10 if count >= 10 else 0))

        if tier >= 10:
            first_attempt = contest.status != "reward_pending"
            if first_attempt:
                await self._db.set_contest_status(contest.id, "reward_pending")
            complete = await self._issue_tier_rewards(contest, tier)
            if complete:
                await self._db.set_contest_status(contest.id, "finished")
                await self._handle_referral_win(contest.owner_tg_id)
            elif first_attempt:
                try:
                    await self._bot.send_message(
                        contest.owner_tg_id,
                        "⚠️ <b>Конкурс завершён, награда зарезервирована.</b>\n\n"
                        "Часть призов временно закончилась. Бот выдаст недостающее "
                        "автоматически, как только администратор пополнит пул.",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                await self._notify_admins(
                    f"⚠️ Награда конкурса #{contest.id} ожидает пополнения пула."
                )
        else:
            await self._db.set_contest_status(contest.id, "expired")
            try:
                await self._bot.send_message(
                    contest.owner_tg_id,
                    f"{E_CROSS} <b>Конкурс завершился</b>\n\n"
                    f"К сожалению, не удалось набрать 10 участников "
                    f"({count} / 10).\n\n"
                    f"Возвращайся завтра — сможешь зарегистрироваться снова! 💪",
                    parse_mode="HTML",
                    reply_markup=back_to_menu_kb(),
                )
            except Exception:
                pass

        logger.info("Scheduler: contest #%d closed (count=%d, tier=%d)", contest.id, count, tier)

    async def _issue_tier_rewards(self, contest, tier: int) -> bool:
        user_tg_id = contest.owner_tg_id
        contest_id = contest.id
        count = max(0, contest.invite_count - contest.invite_count_offset)
        user = await self._db.get_user_by_tg_id(user_tg_id)
        user_username = user.username if user else None
        display_name = html.escape(
            f"@{user_username}"
            if user_username
            else (user.first_name if user and user.first_name else "друг")
        )

        tier_label = TIER_30_TEXT if tier >= 30 else (TIER_20_TEXT if tier >= 20 else TIER_10_TEXT)
        complete = True

        state1, account1 = await self._db.claim_contest_reward_account(
            contest_id, 1, user_tg_id, user_username
        )
        if account1 and state1 == "pending_delivery":
            parts = account1.data.split(":", 1)
            phone1 = parts[0].strip()
            try:
                from bot.keyboards.inline import get_code_kb
                notify_template = await self._db.get_setting("notify_text", "")
                if notify_template:
                    winner_text = html.escape(notify_template).replace(
                        "{account}", f"<code>{html.escape(phone1)}</code>"
                    )
                    winner_text += (
                        f"\n\nУчастников собрано: <b>{count}</b>\n"
                        f"Награда: {tier_label}\n\n"
                        "Нажми кнопку ниже чтобы получить код входа 👇"
                    )
                else:
                    winner_text = (
                        f"{EMOJI_TROPHY} <b>Поздравляем! Ты выиграл конкурс!</b>\n\n"
                        f"Участников собрано: <b>{count}</b>\n"
                        f"Награда: {tier_label}\n\n"
                        "📱 <b>Аккаунт #1:</b>\n"
                        f"Номер телефона: <code>{html.escape(phone1)}</code>\n\n"
                        "Нажми кнопку ниже чтобы получить код входа 👇"
                    )
                await self._bot.send_message(
                    user_tg_id,
                    winner_text,
                    parse_mode="HTML",
                    reply_markup=get_code_kb(account1.id),
                )
                await self._db.mark_account_delivered(account1.id)
            except Exception as exc:
                logger.warning("Cannot deliver contest account #%s: %s", account1.id, exc)
                complete = False
            else:
                await self._check_low_stock()
        elif account1 is None:
            complete = False

        if tier >= 20:
            promo_state, promo = await self._db.claim_contest_reward_promo(
                contest_id, user_tg_id
            )
            if promo and promo_state == "pending_delivery":
                try:
                    await self._bot.send_message(
                        user_tg_id,
                        f"🎟 <b>Твой промокод для @feAutoSenderbot:</b>\n\n"
                        f"<code>{promo.code}</code>\n\n"
                        f"Вводи в боте @feAutoSenderbot для активации <b>2 дней рассылки</b>!\n"
                        f"👉 https://t.me/feAutoSenderbot",
                        parse_mode="HTML",
                    )
                    await self._db.mark_promo_delivered(promo.id)
                except Exception as exc:
                    logger.warning("Cannot deliver contest promo #%s: %s", promo.id, exc)
                    complete = False
                else:
                    await self._check_low_stock()
            elif promo is None:
                complete = False
                logger.warning("No promo available for contest #%s", contest_id)

        if tier >= 30:
            state2, account2 = await self._db.claim_contest_reward_account(
                contest_id, 2, user_tg_id, user_username
            )
            if account2 and state2 == "pending_delivery":
                parts2 = account2.data.split(":", 1)
                phone2 = parts2[0].strip()
                try:
                    from bot.keyboards.inline import get_code_kb
                    await self._bot.send_message(
                        user_tg_id,
                        f"📱 <b>Аккаунт #2:</b>\n"
                        f"Номер телефона: <code>{phone2}</code>\n\n"
                        "Нажми кнопку ниже чтобы получить код входа 👇",
                        parse_mode="HTML",
                        reply_markup=get_code_kb(account2.id),
                    )
                    await self._db.mark_account_delivered(account2.id)
                except Exception as exc:
                    logger.warning("Cannot deliver contest account #%s: %s", account2.id, exc)
                    complete = False
                else:
                    await self._check_low_stock()
            elif account2 is None:
                complete = False

        if complete:
            await self._send_warmup_message(user_tg_id, display_name)
            await self._send_review_request(user_tg_id)
        return complete

    async def _retry_pending_rewards(self) -> None:
        from bot.services.account_issuer import AccountIssuerService

        issuer = AccountIssuerService(self._bot, self._db, self._config)
        for purchase in await self._db.get_pending_purchase_deliveries():
            try:
                user = await self._db.get_user_by_tg_id(purchase.user_tg_id)
                username = user.username if user else None
                state, account = await self._db.fulfill_purchase(
                    purchase.invoice_id, purchase.user_tg_id, username
                )
                if account is None:
                    continue
                delivered = await issuer.deliver(
                    account,
                    purchase.user_tg_id,
                    username,
                    notify_admins=state == "issued",
                )
                if delivered and state == "issued":
                    await self._db.add_log(
                        "account_bought_auto",
                        f"user={purchase.user_tg_id} invoice={purchase.invoice_id}",
                    )
            except Exception:
                logger.exception(
                    "Cannot retry purchase delivery for invoice %s",
                    purchase.invoice_id,
                )

        for contest in await self._db.get_reward_pending_contests():
            try:
                await self._close_one(contest)
            except Exception:
                logger.exception("Cannot retry reward for contest #%s", contest.id)

        for user_tg_id in await self._db.get_pending_referral_reward_user_ids():
            try:
                await self._issue_referral_reward(user_tg_id, notify_pending=False)
            except Exception:
                logger.exception("Cannot retry referral reward for user %s", user_tg_id)

    async def _send_review_request(self, user_tg_id: int) -> None:
        from bot.keyboards.inline import review_request_kb
        try:
            await self._bot.send_message(
                user_tg_id,
                "⭐ <b>Как тебе сервис?</b>\n\n"
                "Оставь отзыв — это займёт 1 минуту и очень помогает нам!\n\n"
                "<i>Твой отзыв будет опубликован в канале с отзывами.</i>",
                parse_mode="HTML",
                reply_markup=review_request_kb(),
            )
        except Exception:
            pass

    async def _send_warmup_message(self, user_tg_id: int, display_name: str) -> None:
        try:
            await self._bot.send_message(
                user_tg_id,
                f"🔥 <b>{display_name}, важный совет!</b>\n\n"
                f"Свежий Telegram-аккаунт нужно прогреть — иначе есть риск ограничений.\n\n"
                f"Специально для этого у нас есть <b>@SrvnkWarmUpAccBot</b>:\n"
                f"• Автоматический прогрев\n"
                f"• Безопасно и быстро\n"
                f"• Работает в фоне\n\n"
                f"Рекомендуем прогреть аккаунт сразу после получения 👇",
                parse_mode="HTML",
                reply_markup=warmup_bot_kb(),
            )
        except Exception:
            pass

    # ── Referral win handling ─────────────────────────────────────────────

    async def _handle_referral_win(self, referee_tg_id: int) -> None:
        ref = await self._db.get_referral_by_referee(referee_tg_id)
        if not ref or ref.won:
            return
        await self._db.mark_referral_won(referee_tg_id)
        won_count = await self._db.count_won_referrals(ref.referrer_tg_id)
        if won_count >= 3:
            already = await self._db.has_referral_reward(ref.referrer_tg_id)
            if not already:
                await self._issue_referral_reward(ref.referrer_tg_id)

    async def _issue_referral_reward(
        self, referrer_tg_id: int, *, notify_pending: bool = True
    ) -> None:
        user = await self._db.get_user_by_tg_id(referrer_tg_id)
        user_username = user.username if user else None
        display_name = html.escape(
            f"@{user_username}"
            if user_username
            else (user.first_name if user and user.first_name else "друг")
        )

        state, account = await self._db.claim_referral_reward_account(
            referrer_tg_id, user_username
        )

        if account and state == "pending_delivery":
            parts = account.data.split(":", 1)
            phone = parts[0].strip()
            try:
                from bot.keyboards.inline import get_code_kb
                await self._bot.send_message(
                    referrer_tg_id,
                    f"{EMOJI_TROPHY} <b>{display_name}, реферальная награда!</b>\n\n"
                    f"Три твоих реферала выиграли конкурс — держи аккаунт в подарок! 🎁\n\n"
                    f"📱 Номер телефона:\n<code>{phone}</code>\n\n"
                    f"Нажми кнопку ниже чтобы получить код входа 👇",
                    parse_mode="HTML",
                    reply_markup=get_code_kb(account.id),
                )
                await self._db.mark_account_delivered(account.id)
            except Exception as exc:
                logger.warning("Cannot deliver referral reward to %s: %s", referrer_tg_id, exc)
                return
            await self._send_warmup_message(referrer_tg_id, display_name)
            await self._check_low_stock()
            logger.info("Referral reward issued to user %d (pool_id=%d)", referrer_tg_id, account.id)
        elif account is None and notify_pending:
            try:
                await self._bot.send_message(
                    referrer_tg_id,
                    f"🎁 <b>{display_name}, реферальная награда!</b>\n\n"
                    f"Три твоих реферала выиграли конкурс — ты заработал аккаунт!\n\n"
                    f"⚠️ К сожалению, аккаунты временно закончились. Администратор добавит — ты получишь первым!",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            await self._notify_admins(
                f"⚠️ Реферальная награда для {referrer_tg_id} — аккаунты закончились!"
            )
