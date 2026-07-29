import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.utils import get_peer_id

if TYPE_CHECKING:
    from bot.services.contest_monitor import ContestMonitorService
    from bot.database.db import Database

logger = logging.getLogger(__name__)

PIARFLOW_BOT = "PiarFlowBot"


class UserbotManager:
    def __init__(self, config) -> None:
        self._config = config
        self._client: Optional[TelegramClient] = None
        self._monitor_client: Optional[TelegramClient] = None
        self._primary_user_id: Optional[int] = None
        self._monitor_user_id: Optional[int] = None
        self._monitor: Optional["ContestMonitorService"] = None
        self._polling_task: Optional[asyncio.Task] = None
        self._entity_warmup_task: Optional[asyncio.Task] = None
        self._monitor_warmup_task: Optional[asyncio.Task] = None
        self._monitor_event_client: Optional[TelegramClient] = None
        self._monitor_event_handlers: list = []
        self._creation_lock = asyncio.Lock()
        self._auth_client: Optional[TelegramClient] = None
        self._auth_phone: Optional[str] = None

    @property
    def client(self) -> Optional[TelegramClient]:
        return self._client

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected()

    @property
    def monitor_client(self) -> Optional[TelegramClient]:
        if self._monitor_client is not None and self._monitor_client.is_connected():
            return self._monitor_client
        if self.is_connected:
            return self._client
        return None

    @property
    def has_dedicated_monitor(self) -> bool:
        return (
            self._monitor_client is not None
            and self._monitor_client.is_connected()
        )

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def start(self, monitor: "ContestMonitorService") -> None:
        self._monitor = monitor
        if not self._config.USERBOT_API_ID or not self._config.USERBOT_API_HASH:
            logger.warning("Userbot API credentials not set — userbot disabled")
            return
        if self._config.USERBOT_SESSION:
            try:
                await asyncio.wait_for(
                    self._connect(refresh_monitoring=False),
                    timeout=30,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Creator userbot connection timed out; bot continues without creation"
                )
                if self._client and self._client.is_connected():
                    await self._client.disconnect()
                self._client = None
                self._primary_user_id = None
            except Exception as exc:
                logger.warning(
                    "Creator userbot failed to start: %s; "
                    "bot continues without contest creation",
                    exc,
                )
                if self._client and self._client.is_connected():
                    await self._client.disconnect()
                self._client = None
                self._primary_user_id = None
        else:
            logger.warning(
                "USERBOT_SESSION is empty — userbot not connected. "
                "Use /auth in the bot to authorize."
            )

        if getattr(self._config, "MONITOR_USERBOT_SESSION", ""):
            try:
                await asyncio.wait_for(
                    self.connect_monitor(refresh_monitoring=False),
                    timeout=20,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Monitor userbot connection timed out — using creator fallback"
                )
            except Exception as exc:
                logger.warning(
                    "Dedicated monitor userbot failed to start: %s — "
                    "using the primary userbot",
                    exc,
                )
        else:
            logger.info(
                "MONITOR_USERBOT_SESSION is empty — channel monitoring "
                "uses the primary userbot"
            )
        await self._refresh_monitoring()

    async def _connect(self, *, refresh_monitoring: bool = True) -> bool:
        if refresh_monitoring:
            await self._stop_monitoring()
        if self._auth_client and self._auth_client.is_connected():
            await self._auth_client.disconnect()
        self._auth_client = None
        self._auth_phone = None
        if self._entity_warmup_task:
            self._entity_warmup_task.cancel()
            try:
                await self._entity_warmup_task
            except asyncio.CancelledError:
                pass
            self._entity_warmup_task = None
        if self._client and self._client.is_connected():
            await self._client.disconnect()
        self._client = None
        self._primary_user_id = None
        self.__dict__.pop("_pf_entity", None)
        self.__dict__.pop("_verified_channel_username", None)
        try:
            session = StringSession(self._config.USERBOT_SESSION)
        except ValueError as exc:
            logger.error(
                "USERBOT_SESSION has an invalid format. Set the variable value "
                "to the session string only, without quotes or USERBOT_SESSION= prefix."
            )
            self._client = None
            raise RuntimeError("USERBOT_SESSION has an invalid format") from exc
        self._client = TelegramClient(
            session,
            self._config.USERBOT_API_ID,
            self._config.USERBOT_API_HASH,
            device_model="Samsung Galaxy S23",
            system_version="Android 13",
            app_version="10.14.1",
            # Telethon will automatically respect ordinary Telegram cooldowns
            # instead of immediately retrying and increasing the restriction.
            flood_sleep_threshold=300,
        )
        await self._client.connect()
        if not await self._client.is_user_authorized():
            logger.warning("Userbot session is invalid — run /auth again")
            await self._client.disconnect()
            self._client = None
            if refresh_monitoring:
                await self._refresh_monitoring()
            return False
        me = await self._client.get_me()
        self._primary_user_id = me.id
        if (
            self._monitor_client is not None
            and self._monitor_client.is_connected()
            and self._monitor_user_id == me.id
        ):
            logger.warning(
                "Monitor session belongs to the newly connected creator "
                "account (%s); disabling the duplicate monitor",
                me.id,
            )
            await self._monitor_client.disconnect()
            self._monitor_client = None
            self._monitor_user_id = None
        logger.info(
            "Creator userbot connected: id=%s username=%s",
            me.id,
            me.username or "<none>",
        )
        # Never call get_dialogs() here: accounts with many chats may need
        # dozens of GetDialogs requests and quickly receive FloodWait. Resolve
        # only the two peers this service actually needs.
        self._entity_warmup_task = asyncio.create_task(
            self._warm_primary_entities()
        )
        if refresh_monitoring:
            await self._refresh_monitoring()
        return True

    async def connect_monitor(self, *, refresh_monitoring: bool = True) -> bool:
        if refresh_monitoring:
            await self._stop_monitoring()
        if self._auth_client and self._auth_client.is_connected():
            await self._auth_client.disconnect()
        self._auth_client = None
        self._auth_phone = None
        if self._monitor_warmup_task:
            self._monitor_warmup_task.cancel()
            try:
                await self._monitor_warmup_task
            except asyncio.CancelledError:
                pass
            self._monitor_warmup_task = None
        if self._monitor_client and self._monitor_client.is_connected():
            await self._monitor_client.disconnect()
        self._monitor_client = None
        self._monitor_user_id = None

        session_string = getattr(
            self._config, "MONITOR_USERBOT_SESSION", ""
        )
        if not session_string:
            if refresh_monitoring:
                await self._refresh_monitoring()
            return False
        try:
            session = StringSession(session_string)
        except ValueError:
            logger.error(
                "MONITOR_USERBOT_SESSION has an invalid format. Set only "
                "the session string, without quotes or variable-name prefix."
            )
            if refresh_monitoring:
                await self._refresh_monitoring()
            return False

        client = TelegramClient(
            session,
            self._config.USERBOT_API_ID,
            self._config.USERBOT_API_HASH,
            device_model="Samsung Galaxy S23 Monitor",
            system_version="Android 13",
            app_version="10.14.1",
            flood_sleep_threshold=300,
        )
        try:
            await client.connect()
            if not await client.is_user_authorized():
                logger.warning(
                    "Monitor userbot session is invalid — run /auth_monitor again"
                )
                await client.disconnect()
                if refresh_monitoring:
                    await self._refresh_monitoring()
                return False
            me = await client.get_me()
            if self._primary_user_id is not None and me.id == self._primary_user_id:
                logger.warning(
                    "Monitor session belongs to the creator account (%s); "
                    "use another Telegram account",
                    me.id,
                )
                await client.disconnect()
                if refresh_monitoring:
                    await self._refresh_monitoring()
                return False

            self._monitor_client = client
            self._monitor_user_id = me.id
            logger.info(
                "Monitor userbot connected: id=%s username=%s",
                me.id,
                me.username or "<none>",
            )
            self._monitor_warmup_task = asyncio.create_task(
                self._warm_monitor_entity()
            )
            if refresh_monitoring:
                await self._refresh_monitoring()
            return True
        except asyncio.CancelledError:
            if client.is_connected():
                await client.disconnect()
            raise
        except Exception:
            if client.is_connected():
                await client.disconnect()
            if refresh_monitoring:
                await self._refresh_monitoring()
            raise

    async def _warm_primary_entities(self) -> None:
        targets = [PIARFLOW_BOT]
        channel_username = (
            getattr(self._config, "CHANNEL_USERNAME", "") or ""
        ).strip().lstrip("@")
        if channel_username:
            targets.append(channel_username)
        await self._warm_entities(
            self._client,
            targets,
            cache_piarflow=True,
            role="creator",
        )

    async def _warm_monitor_entity(self) -> None:
        channel_username = (
            getattr(self._config, "CHANNEL_USERNAME", "") or ""
        ).strip().lstrip("@")
        if not channel_username:
            logger.warning(
                "CHANNEL_USERNAME is empty — the monitor account cannot "
                "pre-load the channel entity"
            )
            return
        await self._warm_entities(
            self._monitor_client,
            [channel_username],
            cache_piarflow=False,
            role="monitor",
        )

    async def _warm_entities(
        self,
        client: TelegramClient,
        targets: list[str],
        *,
        cache_piarflow: bool,
        role: str,
    ) -> None:
        for target in targets:
            try:
                entity = await client.get_entity(target)
                if cache_piarflow and target == PIARFLOW_BOT:
                    self._pf_entity = entity
                logger.info("%s Telegram entity cached: %s", role, target)
            except asyncio.CancelledError:
                raise
            except FloodWaitError as exc:
                logger.warning(
                    "%s entity cache warm-up paused by Telegram FloodWait (%ss); "
                    "startup remains active",
                    role,
                    exc.seconds,
                )
                return
            except Exception as exc:
                logger.warning(
                    "Cannot pre-load %s Telegram entity %s: %s",
                    role,
                    target,
                    exc,
                )

    async def stop(self) -> None:
        await self._stop_monitoring()
        if self._monitor_warmup_task:
            self._monitor_warmup_task.cancel()
            try:
                await self._monitor_warmup_task
            except asyncio.CancelledError:
                pass
            self._monitor_warmup_task = None
        if self._entity_warmup_task:
            self._entity_warmup_task.cancel()
            try:
                await self._entity_warmup_task
            except asyncio.CancelledError:
                pass
            self._entity_warmup_task = None
        if self._monitor_client and self._monitor_client.is_connected():
            await self._monitor_client.disconnect()
        self._monitor_client = None
        self._monitor_user_id = None
        if self._client and self._client.is_connected():
            await self._client.disconnect()
        self._client = None
        self._primary_user_id = None
        if self._auth_client and self._auth_client.is_connected():
            await self._auth_client.disconnect()
        self._auth_client = None
        self._auth_phone = None
        logger.info("Userbot disconnected")

    async def _stop_monitoring(self) -> None:
        if self._polling_task:
            self._polling_task.cancel()
            try:
                await self._polling_task
            except asyncio.CancelledError:
                pass
            self._polling_task = None
        if self._monitor_event_client:
            for handler in self._monitor_event_handlers:
                self._monitor_event_client.remove_event_handler(handler)
        self._monitor_event_client = None
        self._monitor_event_handlers = []

    async def _refresh_monitoring(self) -> None:
        await self._stop_monitoring()
        client = self.monitor_client
        if client is None:
            logger.warning("No connected userbot available for channel monitoring")
            return
        self._attach_events(client)
        self._polling_task = asyncio.create_task(self._fallback_poll_loop(client))

    def _attach_events(self, client: TelegramClient) -> None:
        channel_str = self._config.CHANNEL_ID
        if not channel_str:
            logger.warning("CHANNEL_ID not set — channel monitoring disabled")
            return

        channel_id = int(channel_str)
        logger.info("Attaching channel event handlers for %s", channel_id)

        @client.on(events.MessageEdited())
        async def on_edited(event):
            if event.chat_id != channel_id:
                return
            try:
                await self._monitor.process_update(event.message)
            except Exception as exc:
                logger.exception("Error processing channel update: %s", exc)

        @client.on(events.NewMessage())
        async def on_new(event):
            if event.chat_id != channel_id:
                return
            try:
                await self._monitor.process_update(event.message)
            except Exception as exc:
                logger.exception("Error processing new channel message: %s", exc)

        self._monitor_event_client = client
        self._monitor_event_handlers = [on_edited, on_new]
        role = "dedicated monitor" if client is self._monitor_client else "creator fallback"
        logger.info("Channel monitoring active for %s via %s", channel_id, role)

    async def _fallback_poll_loop(self, client: TelegramClient) -> None:
        await asyncio.sleep(60)
        while True:
            delay = 60
            try:
                if client is self._client and self._creation_lock.locked():
                    await asyncio.sleep(delay)
                    continue
                cooldown = await self._monitor.poll_active_contests(client)
                if cooldown:
                    delay = max(delay, int(cooldown))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Fallback poll error: %s", exc)
            await asyncio.sleep(delay)

    # ── PiarFlowBot helpers ────────────────────────────────────────────────

    async def _resolve_piarflow(self):
        """Resolve @PiarFlowBot entity once and cache it."""
        if not hasattr(self, "_pf_entity"):
            self._pf_entity = await self._client.get_entity(PIARFLOW_BOT)
            logger.info("PiarFlowBot entity resolved: id=%s", self._pf_entity.id)
        return self._pf_entity

    def _pf_listen(self, pf_entity):
        """
        Register one-shot listeners (new + edited) scoped to PiarFlowBot chat.
        Always call BEFORE the action that triggers the response.
        Returns (future, (h_new, h_edit)).
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()

        async def _h_new(event):
            if not future.done():
                logger.info("_pf_listen: NewMessage from PiarFlowBot")
                future.set_result(event.message)

        async def _h_edit(event):
            if not future.done():
                logger.info("_pf_listen: MessageEdited from PiarFlowBot")
                future.set_result(event.message)

        self._client.add_event_handler(_h_new, events.NewMessage(chats=pf_entity))
        self._client.add_event_handler(_h_edit, events.MessageEdited(chats=pf_entity))
        return future, (_h_new, _h_edit)

    async def _pf_wait(self, future, handlers, timeout: float = 8):
        """Await the future prepared by _pf_listen() and remove handlers."""
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("_pf_wait timed out after %ss", timeout)
            return None
        finally:
            for h in handlers:
                self._client.remove_event_handler(h)

    async def _click_button(self, msg, text: str) -> bool:
        """Click an exact label first, then fall back to a substring match."""
        if not msg or not msg.reply_markup:
            logger.warning("_click_button: no markup, looking for '%s'", text)
            return False
        buttons = []
        for row in msg.reply_markup.rows:
            for btn in row.buttons:
                btn_text = getattr(btn, "text", "") or ""
                buttons.append((btn, btn_text))
        needle = text.casefold().strip()
        for exact in (True, False):
            for btn, btn_text in buttons:
                candidate = btn_text.casefold().strip()
                matches = candidate == needle if exact else needle in candidate
                if matches:
                    try:
                        await msg.click(data=btn.data)
                        logger.info("Clicked button '%s'", btn_text)
                        return True
                    except Exception as exc:
                        logger.warning("Click '%s' failed: %s", text, exc)
                        return False
        logger.warning(
            "Button '%s' not found. Available: %s",
            text,
            [repr(label) for _, label in buttons],
        )
        return False

    @staticmethod
    def _extract_channel_id_from_button(button) -> Optional[int]:
        data = getattr(button, "data", None)
        if not data:
            return None
        try:
            parts = data.decode("utf-8", errors="ignore").split(":")
            for part in reversed(parts):
                part = part.strip()
                if part.lstrip("-").isdigit() and len(part) >= 8:
                    return int(part)
        except (AttributeError, UnicodeError):
            return None
        return None

    @staticmethod
    def _extract_channel_id_from_select(msg) -> Optional[int]:
        """
        Parse the channel_id embedded in PiarFlowBot's channel-selection button data.
        Data format examples: b'contests:do_publish:12190:-1004477541143'
        Returns the last integer segment if it looks like a Telegram channel ID.
        """
        if not msg or not msg.reply_markup:
            return None
        for row in msg.reply_markup.rows:
            for btn in row.buttons:
                channel_id = UserbotManager._extract_channel_id_from_button(btn)
                if channel_id is not None:
                    return channel_id
        return None

    async def _click_channel_button(self, msg, channel_id: int) -> Optional[int]:
        """Select the configured publish channel by callback-data ID."""
        if not msg or not msg.reply_markup:
            return None
        for row in msg.reply_markup.rows:
            for button in row.buttons:
                button_channel_id = self._extract_channel_id_from_button(button)
                if button_channel_id == channel_id:
                    await msg.click(data=button.data)
                    logger.info("Selected publish channel by id=%s", channel_id)
                    return button_channel_id
        logger.error(
            "Configured channel %s is absent in PiarFlowBot channel selection",
            channel_id,
        )
        return None

    @staticmethod
    def _extract_link(msg) -> Optional[str]:
        """Extract first t.me link from message text or URL buttons."""
        if not msg:
            return None
        text = msg.text or msg.message or ""
        urls = re.findall(r"https?://t\.me/\S+", text)
        if urls:
            return urls[0].rstrip(")")
        if msg.reply_markup:
            try:
                for row in msg.reply_markup.rows:
                    for btn in row.buttons:
                        url = getattr(btn, "url", None)
                        if url and "t.me" in url:
                            return url
            except Exception:
                pass
        return None

    @staticmethod
    def _extract_msg_id(link: str) -> Optional[int]:
        """
        Extract message_id from a Telegram post link.
        Handles:
          https://t.me/c/1234567890/42   → 42
          https://t.me/channelname/42    → 42
        """
        m = re.search(r"/(\d+)\s*$", link.rstrip("/"))
        if m:
            return int(m.group(1))
        return None

    @staticmethod
    def _button_participant_number(text: str) -> Optional[int]:
        match = re.match(r"^\s*(\d+)\s*участник(?:а|ов)?\b", text, re.IGNORECASE)
        return int(match.group(1)) if match else None

    # ── PiarFlowBot contest creation ───────────────────────────────────────

    async def create_piarflow_contest(
        self,
        contest_id: int,
        participant_number: int,
        username_text: str,
        db: "Database",
        status_message=None,
    ) -> Optional[str]:
        """
        Runs through @PiarFlowBot to create a personal contest.
        Retries up to 3 times with 60-second delays if PiarFlowBot is unresponsive.
        Returns the contest link on success, None on failure.
        Serialised via lock — only one creation at a time.
        """
        if not self.is_connected:
            logger.error("create_piarflow_contest: client not connected")
            return None

        MAX_RETRIES = 3
        RETRY_DELAY = 60

        # Keep the lock during retries and Telegram cooldowns so a second
        # contest cannot start another request burst on the same account.
        async with self._creation_lock:
            for attempt in range(1, MAX_RETRIES + 1):
                retry_delay = RETRY_DELAY
                try:
                    existing_link = await self._find_existing_contest_link(
                        participant_number
                    )
                    if existing_link:
                        msg_id = self._extract_msg_id(existing_link)
                        await db.set_contest_piarflow(
                            contest_id, msg_id, existing_link
                        )
                        await db.add_log(
                            "piarflow_contest_recovered",
                            f"contest={contest_id} participant={participant_number} "
                            f"link={existing_link}",
                        )
                        logger.info(
                            "Contest #%d recovered from channel: %s",
                            contest_id,
                            existing_link,
                        )
                        return existing_link
                    link = await self._run_piarflow_flow(
                        contest_id, participant_number, username_text
                    )
                    if link:
                        msg_id = self._extract_msg_id(link)
                        await db.set_contest_piarflow(contest_id, msg_id, link)
                        await db.add_log(
                            "piarflow_contest_created",
                            f"contest={contest_id} participant={participant_number} link={link}",
                        )
                        logger.info(
                            "Contest #%d created: participant=%d link=%s",
                            contest_id, participant_number, link,
                        )
                        return link
                    await db.add_log(
                        "piarflow_contest_failed",
                        f"contest={contest_id} participant={participant_number} attempt={attempt}",
                    )
                except FloodWaitError as exc:
                    retry_delay = max(RETRY_DELAY, int(exc.seconds) + 5)
                    logger.warning(
                        "Telegram FloodWait for %ss while creating contest #%d; "
                        "waiting %ss before retry",
                        exc.seconds,
                        contest_id,
                        retry_delay,
                    )
                    await db.add_log(
                        "piarflow_flood_wait",
                        f"contest={contest_id} attempt={attempt} seconds={exc.seconds}",
                    )
                except Exception as exc:
                    logger.exception(
                        "PF attempt %d/%d error for contest %d: %s",
                        attempt, MAX_RETRIES, contest_id, exc,
                    )
                    await db.add_log(
                        "piarflow_error",
                        f"contest={contest_id} attempt={attempt} error={exc}",
                    )

                if attempt < MAX_RETRIES:
                    logger.warning(
                        "PF attempt %d/%d failed, retrying in %ds",
                        attempt,
                        MAX_RETRIES,
                        retry_delay,
                    )
                    if status_message:
                        try:
                            await status_message.edit_text(
                                f"⏳ PiarFlowBot не отвечает — попытка {attempt}/{MAX_RETRIES}.\n"
                                f"Повторяем через {retry_delay} сек...\n\n"
                                f"Пожалуйста, подожди — бот работает 🔄"
                            )
                        except Exception:
                            pass
                    await asyncio.sleep(retry_delay)

        return None

    async def _find_existing_contest_link(
        self, participant_number: int
    ) -> Optional[str]:
        """Find an already-published post before starting a destructive retry."""
        channel_username = await self._get_verified_channel_username()
        channel_id = int(self._config.CHANNEL_ID)
        channel_ref = channel_username or channel_id
        messages = await self._client.get_messages(channel_ref, limit=50)
        for message in messages:
            if not message.reply_markup:
                continue
            for row in message.reply_markup.rows:
                for button in row.buttons:
                    button_number = self._button_participant_number(
                        getattr(button, "text", "") or ""
                    )
                    if button_number == participant_number:
                        if channel_username:
                            return (
                                f"https://t.me/{channel_username}/{message.id}"
                            )
                        peer_id = str(abs(channel_id))
                        if peer_id.startswith("100"):
                            peer_id = peer_id[3:]
                        return f"https://t.me/c/{peer_id}/{message.id}"
        return None

    async def _get_verified_channel_username(self) -> str:
        if hasattr(self, "_verified_channel_username"):
            return self._verified_channel_username
        channel_username = (
            getattr(self._config, "CHANNEL_USERNAME", "") or ""
        ).strip().lstrip("@")
        if not channel_username:
            self._verified_channel_username = ""
            return ""

        entity = await self._client.get_entity(channel_username)
        actual_channel_id = get_peer_id(entity)
        configured_channel_id = int(self._config.CHANNEL_ID)
        if actual_channel_id != configured_channel_id:
            raise RuntimeError(
                "CHANNEL_USERNAME points to another channel: "
                f"{channel_username}={actual_channel_id}, "
                f"CHANNEL_ID={configured_channel_id}"
            )
        self._verified_channel_username = channel_username
        return channel_username

    async def _run_piarflow_flow(
        self,
        contest_id: int,
        participant_number: int,
        username_text: str,
    ) -> Optional[str]:
        c = self._client
        pf = await self._resolve_piarflow()
        channel_id = int(self._config.CHANNEL_ID)
        channel_username = await self._get_verified_channel_username()

        # Register channel listener BEFORE the flow to catch the published post
        chan_future: asyncio.Future = asyncio.get_running_loop().create_future()

        async def _chan_post_handler(event):
            if event.chat_id != channel_id or chan_future.done():
                return
            msg = event.message
            if not msg.reply_markup:
                return
            for row in msg.reply_markup.rows:
                for btn in row.buttons:
                    t = getattr(btn, "text", "") or ""
                    if self._button_participant_number(t) == participant_number:
                        logger.info(
                            "Channel post detected for participant #%d, msg_id=%d",
                            participant_number, msg.id,
                        )
                        chan_future.set_result(msg)
                        return

        self._client.add_event_handler(_chan_post_handler, events.NewMessage())
        try:
            return await self._pf_steps(
                c, pf, contest_id, participant_number, username_text,
                chan_future, channel_id, channel_username,
            )
        finally:
            self._client.remove_event_handler(_chan_post_handler)

    async def _pf_steps(
        self,
        c,
        pf,
        contest_id: int,
        participant_number: int,
        username_text: str,
        chan_future: asyncio.Future,
        channel_id: int,
        channel_username: str,
    ) -> Optional[str]:
        def listen():
            return self._pf_listen(pf)

        async def wait(f, h, t=8):
            return await self._pf_wait(f, h, t)

        # ── 1: /start ──────────────────────────────────────────────────────
        f, h = listen()
        await c.send_message(PIARFLOW_BOT, "/start")
        msg = await wait(f, h, 10)
        if not msg:
            logger.error("PF[1/start] no response")
            return None
        await asyncio.sleep(2)

        # ── 2: Продать трафик ──────────────────────────────────────────────
        f, h = listen()
        await self._click_button(msg, "Продать трафик")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[2/Продать трафик] no response")
            return None
        await asyncio.sleep(2)

        # ── 3: Конкурсы ────────────────────────────────────────────────────
        f, h = listen()
        await self._click_button(msg, "Конкурсы")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[3/Конкурсы] no response")
            return None
        await asyncio.sleep(2)

        # ── 4: Создать конкурс ─────────────────────────────────────────────
        f, h = listen()
        await self._click_button(msg, "Создать конкурс")
        msg = await wait(f, h, 15)
        if not msg:
            logger.error("PF[4/Создать конкурс] no response")
            return None
        await asyncio.sleep(2)

        # ── 5: 1/8 Пост — contest text ─────────────────────────────────────
        f, h = listen()
        await c.send_message(PIARFLOW_BOT, username_text)
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[5/1/8 Пост] no response")
            return None
        await asyncio.sleep(2)

        # ── 6: 2/8 Обложка — Без медиа ────────────────────────────────────
        f, h = listen()
        await self._click_button(msg, "Без медиа")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[6/2/8 Без медиа] no response")
            return None
        await asyncio.sleep(2)

        # ── 7: 3/8 Кнопка — "N участник" as button text ───────────────────
        f, h = listen()
        await c.send_message(PIARFLOW_BOT, f"{participant_number} участник")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[7/3/8 Кнопка] no response")
            return None
        await asyncio.sleep(2)

        # ── 8: 4/8 Фильтр входа — 1 task (subscribe to our channel) ───────
        f, h = listen()
        await self._click_button(msg, "1")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[8/4/8 Фильтр] no response")
            return None
        await asyncio.sleep(2)

        # ── 9: 5/8 Нет заданий — Не пускать без заданий ───────────────────
        f, h = listen()
        await self._click_button(msg, "Не пускать без заданий")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[9/5/8 Не пускать без заданий] no response")
            return None
        await asyncio.sleep(2)

        # ── 10: 6/8 Отписка — Исключать после отписки ─────────────────────
        f, h = listen()
        await self._click_button(msg, "Исключать после отписки")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[10/6/8 Исключать после отписки] no response")
            return None
        await asyncio.sleep(2)

        # ── 11: 7/8 Победители — 1 winner ─────────────────────────────────
        f, h = listen()
        await c.send_message(PIARFLOW_BOT, "1")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[11/7/8 Победители] no response")
            return None
        await asyncio.sleep(2)

        # ── 12: 8/8 Завершение — По участникам ────────────────────────────
        f, h = listen()
        await self._click_button(msg, "По участникам")
        msg = await wait(f, h)
        if not msg:
            logger.error("PF[12/8/8 Завершение] no response")
            return None
        await asyncio.sleep(2)

        # ── 13: 8/8 Значение — send 1000 so PiarFlowBot contest never auto-ends;
        # the bot issues the account via its own channel-monitoring threshold.
        pf_queue: asyncio.Queue = asyncio.Queue()

        async def _q_h(event):
            await pf_queue.put(event.message)

        self._client.add_event_handler(_q_h, events.NewMessage(chats=pf))
        try:
            await c.send_message(PIARFLOW_BOT, "1000")
            last_msg = None
            for _ in range(3):
                try:
                    m = await asyncio.wait_for(pf_queue.get(), timeout=12)
                    last_msg = m
                    logger.debug("PF[13] received batch message, text=%r", (m.text or "")[:60])
                except asyncio.TimeoutError:
                    break
        finally:
            self._client.remove_event_handler(_q_h)

        if not last_msg:
            logger.error("PF[13/8/8 Значение] no messages received after threshold")
            return None
        await asyncio.sleep(2)

        # ── 14: Опубликовать (from "Preview готов к публикации") ───────────
        f, h = listen()
        await self._click_button(last_msg, "Опубликовать")
        msg = await wait(f, h, 10)
        if not msg:
            logger.error("PF[14/Опубликовать preview] no response")
            return None
        await asyncio.sleep(2)

        # Extract the real channel_id from PiarFlowBot's channel selection
        # button data (format: b"contests:...:CHANNEL_ID"), which is more
        # reliable than the config value.
        effective_channel_id = channel_id
        logger.info("PF publish channel_id: %d", effective_channel_id)
        peer_id = str(abs(effective_channel_id))[3:]  # -100XXXXXXXXXX → XXXXXXXXXX
        chan_username = channel_username

        def _build_link(msg_id: int) -> str:
            if chan_username:
                return f"https://t.me/{chan_username}/{msg_id}"
            return f"https://t.me/c/{peer_id}/{msg_id}"

        # ── 15: Select channel — publishes contest to channel ─────────────
        f, h = listen()
        selected_channel_id = await self._click_channel_button(msg, channel_id)
        if selected_channel_id is None:
            for handler in h:
                self._client.remove_event_handler(handler)
            return None
        published_response = await wait(f, h, 12)
        response_link = self._extract_link(published_response)
        expected_link_prefix = (
            f"https://t.me/{chan_username}/"
            if chan_username
            else f"https://t.me/c/{peer_id}/"
        )
        response_msg_id = None
        if response_link and response_link.startswith(expected_link_prefix):
            response_msg_id = self._extract_msg_id(response_link)
        if response_msg_id is not None:
            link = _build_link(response_msg_id)
            logger.info("Contest #%d link (PiarFlow response): %s", contest_id, link)
            return link

        # ── Obtain channel post link ─────────────────────────────────────

        # Primary: event-based (registered before flow started)
        try:
            chan_msg = await asyncio.wait_for(asyncio.shield(chan_future), timeout=20)
            link = _build_link(chan_msg.id)
            logger.info("Contest #%d link (event): %s", contest_id, link)
            return link
        except asyncio.TimeoutError:
            logger.warning("Chan event timeout for participant #%d, trying get_messages", participant_number)

        # Fallback: scan recent channel messages directly
        try:
            await asyncio.sleep(1)
            msgs = await c.get_messages(effective_channel_id, limit=15)
            for m in msgs:
                if not m.reply_markup:
                    continue
                for row in m.reply_markup.rows:
                    for btn in row.buttons:
                        t = getattr(btn, "text", "") or ""
                        if self._button_participant_number(t) == participant_number:
                            link = _build_link(m.id)
                            logger.info("Contest #%d link (scan): %s", contest_id, link)
                            return link
        except Exception as exc:
            logger.warning("Channel scan failed for participant #%d: %s", participant_number, exc)

        logger.error("PF: could not obtain link for contest #%d participant #%d", contest_id, participant_number)
        return None

    # ── Account code retrieval ─────────────────────────────────────────────

    async def get_telegram_auth_code(self, phone: str, session_string: str) -> Optional[str]:
        """
        Read the most recent auth code already delivered to the account session
        (message from 777000). Does NOT call send_code_request — the code must
        have been triggered by the user logging in on a device.
        """
        account_client = TelegramClient(
            StringSession(session_string),
            self._config.USERBOT_API_ID,
            self._config.USERBOT_API_HASH,
            device_model="Windows PC",
            system_version="Windows 10",
        )
        try:
            await account_client.connect()
            if not await account_client.is_user_authorized():
                logger.warning("Account session expired for %s", phone)
                return None

            msgs = await account_client.get_messages(777000, limit=5)
            for msg in msgs:
                msg_date = getattr(msg, "date", None)
                if msg_date:
                    if msg_date.tzinfo is None:
                        msg_date = msg_date.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) - msg_date > timedelta(minutes=10):
                        continue
                text = getattr(msg, "message", "") or ""
                m = re.search(r"\b(\d{5,6})\b", text)
                if m:
                    logger.info("Auth code found in history for %s", phone)
                    return m.group(1)

            logger.warning("No auth code found in 777000 history for %s", phone)
            return None

        finally:
            try:
                if account_client.is_connected():
                    await account_client.disconnect()
            except Exception:
                pass

    # ── Auth helpers ───────────────────────────────────────────────────────

    async def send_code(self, phone: str) -> None:
        await self.cancel_auth()
        self._auth_client = TelegramClient(
            StringSession(""),
            self._config.USERBOT_API_ID,
            self._config.USERBOT_API_HASH,
        )
        try:
            await self._auth_client.connect()
            await self._auth_client.send_code_request(phone)
            self._auth_phone = phone
        except Exception:
            await self.cancel_auth()
            raise

    async def cancel_auth(self) -> None:
        if self._auth_client and self._auth_client.is_connected():
            try:
                await self._auth_client.disconnect()
            except Exception as exc:
                logger.debug("Cannot disconnect auth client: %s", exc)
        self._auth_client = None
        self._auth_phone = None

    async def sign_in(self, code: str) -> str:
        if not self._auth_client or not self._auth_phone:
            raise RuntimeError("Authorization session has expired")
        await self._auth_client.sign_in(self._auth_phone, code)
        return self._auth_client.session.save()

    async def sign_in_2fa(self, password: str) -> str:
        if not self._auth_client:
            raise RuntimeError("Authorization session has expired")
        await self._auth_client.sign_in(password=password)
        return self._auth_client.session.save()

    def get_session_string(self) -> str:
        if self._auth_client:
            return self._auth_client.session.save()
        return ""
