import asyncio
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from telethon.errors import FloodWaitError

from bot.config import Config
from bot.database.db import Database
from bot.handlers.user import _build_progress_text
from bot.middlewares.subscription import is_subscribed_member
from bot.services.account_issuer import AccountIssuerService
from bot.services.contest_monitor import ContestMonitorService, _parse_button_stats
from bot.services.contest_scheduler import ContestSchedulerService
from bot.storage import prepare_storage
from bot.userbot.manager import UserbotManager


class FakeBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))

    async def get_chat(self, chat_id):
        return SimpleNamespace(
            id=chat_id,
            username=f"user{chat_id}",
            first_name="Test",
        )


class DatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "bot.db")
        self.db = Database(self.path)
        await self.db.init()

    async def asyncTearDown(self):
        await self.db.close()
        self._tmp.cleanup()

    async def test_fresh_database_supports_ads_and_counts_only_new_promos(self):
        item = await self.db.add_ads_item("project", "Project", "<b>Text</b>")
        self.assertEqual(item.text, "<b>Text</b>")

        added = await self.db.add_promo_codes(["ONE", "ONE", "TWO"], 10)
        self.assertEqual(added, 2)
        self.assertEqual(await self.db.get_free_promo_count(), 2)

    async def test_online_backup_contains_current_wal_data(self):
        await self.db.get_or_create_user(42, "alice", "Alice")
        backup_path = str(Path(self._tmp.name) / "backup" / "bot.db")

        await self.db.backup_to(backup_path)

        conn = sqlite3.connect(backup_path)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(
                conn.execute("SELECT tg_id FROM users").fetchone()[0],
                42,
            )
        finally:
            conn.close()

    async def test_scheduler_resolves_missing_user_before_contest_launch(self):
        scheduler = ContestSchedulerService(
            FakeBot(),
            self.db,
            SimpleNamespace(ADMIN_IDS=[]),
            manager=None,
        )

        text = await scheduler._get_username_text(42)

        self.assertEqual(text, "@user42")
        stored = await self.db.get_user_by_tg_id(42)
        self.assertEqual(stored.username, "user42")

    async def test_purchase_fulfillment_is_idempotent(self):
        await self.db.add_accounts(["+100:session-1", "+200:session-2"], 10)
        await self.db.create_purchase(42, "invoice-1", "0.5")

        results = await asyncio.gather(
            self.db.fulfill_purchase("invoice-1", 42, "alice"),
            self.db.fulfill_purchase("invoice-1", 42, "alice"),
        )

        self.assertEqual({result[0] for result in results}, {"issued", "already_paid"})
        self.assertEqual(results[0][1].id, results[1][1].id)
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)
        self.assertEqual(await self.db.get_free_accounts_count(), 1)

    async def test_account_delivery_reservation_prevents_duplicate_messages(self):
        await self.db.add_accounts(["+100:session"], 10)
        await self.db.create_purchase(42, "invoice-delivery", "0.5")
        _, account = await self.db.fulfill_purchase(
            "invoice-delivery", 42, "alice"
        )
        bot = FakeBot()
        issuer = AccountIssuerService(
            bot, self.db, SimpleNamespace(ADMIN_IDS=[])
        )

        results = await asyncio.gather(
            issuer.deliver(account, 42, "alice"),
            issuer.deliver(account, 42, "alice"),
        )

        self.assertEqual(results.count(True), 1)
        account_messages = [
            text for chat_id, text, _ in bot.messages
            if chat_id == 42 and "+100" in text
        ]
        self.assertEqual(len(account_messages), 1)

    async def test_failed_delivery_reservation_can_be_retried(self):
        await self.db.add_accounts(["+100:session"], 10)
        account = await self.db.claim_free_account()
        await self.db.record_issued_account(account.id, 42, "alice", None)

        self.assertEqual(await self.db.begin_account_delivery(account.id), 0)
        self.assertIsNone(await self.db.begin_account_delivery(account.id))
        await self.db.finish_account_delivery(
            account.id, delivered=False, failure_state=0
        )
        self.assertEqual(await self.db.begin_account_delivery(account.id), 0)
        await self.db.finish_account_delivery(account.id, delivered=True)
        self.assertIsNone(await self.db.begin_account_delivery(account.id))
        self.assertEqual(
            await self.db.begin_account_delivery(
                account.id, allow_redelivery=True
            ),
            1,
        )

    async def test_promo_delivery_reservation_is_idempotent(self):
        await self.db.add_promo_codes(["PROMO"], 10)
        contest = await self.db.create_contest(42, "-1001", 5, 1, "active")
        _, promo = await self.db.claim_contest_reward_promo(contest.id, 42)

        results = await asyncio.gather(
            self.db.begin_promo_delivery(promo.id),
            self.db.begin_promo_delivery(promo.id),
        )

        self.assertEqual(results.count(True), 1)
        await self.db.finish_promo_delivery(promo.id, delivered=False)
        self.assertTrue(await self.db.begin_promo_delivery(promo.id))

    async def test_paid_purchase_waits_for_stock_and_is_discoverable_for_retry(self):
        await self.db.create_purchase(42, "invoice-waiting", "0.5")
        state, account = await self.db.fulfill_purchase(
            "invoice-waiting", 42, "alice"
        )
        self.assertEqual((state, account), ("no_stock", None))

        pending = await self.db.get_pending_purchase_deliveries()
        self.assertEqual([item.invoice_id for item in pending], ["invoice-waiting"])

        await self.db.add_accounts(["+100:session"], 10)
        state, account = await self.db.fulfill_purchase(
            "invoice-waiting", 42, "alice"
        )
        self.assertEqual(state, "issued")
        self.assertIsNotNone(account)
        await self.db.mark_account_delivered(account.id)
        self.assertEqual(await self.db.get_pending_purchase_deliveries(), [])

    async def test_account_code_ownership_is_enforced_by_database(self):
        await self.db.add_accounts(["+100:session"], 10)
        account = await self.db.claim_free_account()
        await self.db.record_issued_account(account.id, 42, "alice", None)

        self.assertTrue(await self.db.is_account_issued_to(account.id, 42))
        self.assertFalse(await self.db.is_account_issued_to(account.id, 99))

    async def test_duplicate_accounts_are_not_added_twice(self):
        self.assertEqual(
            await self.db.add_accounts(
                ["+100:session", "+100:session", "  +100:session  "], 10
            ),
            1,
        )
        self.assertEqual(await self.db.add_accounts(["+100:new-session"], 10), 0)
        self.assertEqual(await self.db.get_free_accounts_count(), 1)

    async def test_contest_reward_slots_are_idempotent(self):
        await self.db.add_accounts(["+100:s1", "+200:s2", "+300:s3"], 10)
        await self.db.add_promo_codes(["PROMO"], 10)
        contest = await self.db.create_contest(42, "-1001", 10, 1, "active")

        state1, account1 = await self.db.claim_contest_reward_account(
            contest.id, 1, 42, "alice"
        )
        state1_retry, account1_retry = await self.db.claim_contest_reward_account(
            contest.id, 1, 42, "alice"
        )
        promo_state, promo = await self.db.claim_contest_reward_promo(contest.id, 42)
        promo_retry_state, promo_retry = await self.db.claim_contest_reward_promo(
            contest.id, 42
        )

        self.assertEqual(state1, "pending_delivery")
        self.assertEqual(state1_retry, "pending_delivery")
        self.assertEqual(account1.id, account1_retry.id)
        self.assertEqual(promo_state, "pending_delivery")
        self.assertEqual(promo_retry_state, "pending_delivery")
        self.assertEqual(promo.id, promo_retry.id)
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)

    async def test_concurrent_contest_creation_does_not_duplicate_numbers_or_owner(self):
        first, second = await asyncio.gather(
            self.db.create_contest(41, "-1001", 10, 1, "pending"),
            self.db.create_contest(42, "-1001", 10, 1, "pending"),
        )
        self.assertNotEqual(first.participant_number, second.participant_number)

        same_owner = await asyncio.gather(
            self.db.create_contest(99, "-1001", 10, 1, "pending"),
            self.db.create_contest(99, "-1001", 10, 1, "pending"),
        )
        self.assertEqual(same_owner[0].id, same_owner[1].id)

    async def test_referral_reward_retries_after_stock_arrives(self):
        state, account = await self.db.claim_referral_reward_account(42, "alice")
        self.assertEqual((state, account), ("no_stock", None))
        self.assertEqual(await self.db.get_pending_referral_reward_user_ids(), [42])

        await self.db.add_accounts(["+100:session"], 10)
        state, account = await self.db.claim_referral_reward_account(42, "alice")
        self.assertEqual(state, "pending_delivery")
        await self.db.mark_account_delivered(account.id)

        self.assertEqual(await self.db.get_pending_referral_reward_user_ids(), [])
        self.assertTrue(await self.db.has_referral_reward(42))

    async def test_contest_reward_waits_for_stock_then_finishes_once(self):
        bot = FakeBot()
        config = SimpleNamespace(ADMIN_IDS=[])
        scheduler = ContestSchedulerService(bot, self.db, config, manager=None)
        contest = await self.db.create_contest(42, "-1001", 10, 1, "active")
        await self.db.update_contest_invite_count(contest.id, 10)

        self.assertTrue(await scheduler.close_contest(contest.id))
        self.assertEqual((await self.db.get_contest(contest.id)).status, "reward_pending")

        await self.db.add_accounts(["+100:session"], 10)
        await scheduler._retry_pending_rewards()
        self.assertEqual((await self.db.get_contest(contest.id)).status, "finished")
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)

        await scheduler._retry_pending_rewards()
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)

    async def test_contest_reward_shortage_notifies_admin_with_details(self):
        bot = FakeBot()
        config = SimpleNamespace(ADMIN_IDS=[999])
        scheduler = ContestSchedulerService(bot, self.db, config, manager=None)
        contest = await self.db.create_contest(42, "-1001", 10, 1, "active")
        await self.db.update_contest_invite_count(contest.id, 10)

        self.assertTrue(await scheduler.close_contest(contest.id))

        admin_messages = [text for chat_id, text, _ in bot.messages if chat_id == 999]
        self.assertEqual(len(admin_messages), 1)
        self.assertIn("основной аккаунт (слот 1) — нет в наличии", admin_messages[0])
        self.assertIn("аккаунтов — 0", admin_messages[0])
        self.assertIn(f"Конкурс #{contest.id}", admin_messages[0])

        # Retrying while still out of stock must not spam a second admin alert.
        await scheduler._retry_pending_rewards()
        admin_messages_after_retry = [
            text for chat_id, text, _ in bot.messages if chat_id == 999
        ]
        self.assertEqual(len(admin_messages_after_retry), 1)

    async def test_referral_reward_shortage_notifies_admin_with_details(self):
        bot = FakeBot()
        config = SimpleNamespace(ADMIN_IDS=[999])
        scheduler = ContestSchedulerService(bot, self.db, config, manager=None)

        await scheduler._issue_referral_reward(42)

        admin_messages = [text for chat_id, text, _ in bot.messages if chat_id == 999]
        self.assertEqual(len(admin_messages), 1)
        self.assertIn("Не хватает: 1 аккаунт", admin_messages[0])
        self.assertIn("свободно в пуле: 0", admin_messages[0])

    async def test_contest_uses_its_stored_dynamic_threshold(self):
        bot = FakeBot()
        scheduler = ContestSchedulerService(
            bot, self.db, SimpleNamespace(ADMIN_IDS=[]), manager=None
        )
        await self.db.add_accounts(["+100:session"], 10)
        contest = await self.db.create_contest(42, "-1001", 5, 1, "active")
        await self.db.update_contest_invite_count(contest.id, 5)

        self.assertTrue(await scheduler.close_contest(contest.id))

        self.assertEqual(
            (await self.db.get_contest(contest.id)).status, "finished"
        )
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)

    async def test_closing_contest_atomically_freezes_invite_count(self):
        contest = await self.db.create_contest(
            42, "-1001", 5, 1, "active"
        )
        await self.db.update_contest_invite_count(contest.id, 5)

        frozen, first_attempt = await self.db.begin_contest_close(contest.id)
        after_late_update = await self.db.update_contest_invite_count(
            contest.id, 15
        )

        self.assertTrue(first_attempt)
        self.assertEqual(frozen.status, "reward_pending")
        self.assertEqual(frozen.invite_count, 5)
        self.assertEqual(after_late_update.invite_count, 5)

    async def test_disconnected_creator_keeps_contests_pending_for_retry(self):
        contest = await self.db.create_contest(
            42, "-1001", 5, 1, "pending"
        )
        bot = FakeBot()
        scheduler = ContestSchedulerService(
            bot,
            self.db,
            SimpleNamespace(ADMIN_IDS=[999]),
            manager=SimpleNamespace(is_connected=False),
        )

        self.assertFalse(await scheduler._launch_all_pending())

        self.assertEqual(
            (await self.db.get_contest(contest.id)).status, "pending"
        )
        self.assertFalse(any(chat_id == 42 for chat_id, _, _ in bot.messages))
        self.assertTrue(any(chat_id == 999 for chat_id, _, _ in bot.messages))

    async def test_failed_reward_delivery_retries_same_reserved_account(self):
        class FlakyBot(FakeBot):
            def __init__(self):
                super().__init__()
                self.fail_reward_once = True

            async def send_message(self, chat_id, text, **kwargs):
                if self.fail_reward_once and "+100" in text:
                    self.fail_reward_once = False
                    raise RuntimeError("temporary Telegram error")
                await super().send_message(chat_id, text, **kwargs)

        bot = FlakyBot()
        config = SimpleNamespace(ADMIN_IDS=[])
        scheduler = ContestSchedulerService(bot, self.db, config, manager=None)
        await self.db.add_accounts(["+100:session", "+200:session"], 10)
        contest = await self.db.create_contest(42, "-1001", 10, 1, "active")
        await self.db.update_contest_invite_count(contest.id, 10)

        self.assertTrue(await scheduler.close_contest(contest.id))
        self.assertEqual((await self.db.get_contest(contest.id)).status, "reward_pending")
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)

        await scheduler._retry_pending_rewards()

        self.assertEqual((await self.db.get_contest(contest.id)).status, "finished")
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)
        self.assertEqual(await self.db.get_free_accounts_count(), 1)
        delivered = [text for _, text, _ in bot.messages if "+100" in text]
        self.assertEqual(len(delivered), 1)

    async def test_concurrent_contest_close_delivers_reward_only_once(self):
        bot = FakeBot()
        config = SimpleNamespace(ADMIN_IDS=[])
        scheduler = ContestSchedulerService(bot, self.db, config, manager=None)
        await self.db.add_accounts(["+100:session"], 10)
        contest = await self.db.create_contest(42, "-1001", 10, 1, "active")
        await self.db.update_contest_invite_count(contest.id, 10)

        results = await asyncio.gather(
            scheduler.close_contest(contest.id),
            scheduler.close_contest(contest.id),
        )

        self.assertEqual(results.count(True), 1)
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)
        reward_messages = [
            text for chat_id, text, _ in bot.messages
            if chat_id == 42 and "+100" in text
        ]
        self.assertEqual(len(reward_messages), 1)

    async def test_contest_close_uses_latest_count_for_tier_20(self):
        bot = FakeBot()
        config = SimpleNamespace(ADMIN_IDS=[])
        scheduler = ContestSchedulerService(bot, self.db, config, manager=None)
        await self.db.add_accounts(["+100:session"], 10)
        await self.db.add_promo_codes(["PROMO20"], 10)
        contest = await self.db.create_contest(42, "-1001", 10, 1, "active")
        await self.db.update_contest_invite_count(contest.id, 9)
        stale_contest = await self.db.get_contest(contest.id)
        await self.db.update_contest_invite_count(contest.id, 20)

        self.assertTrue(await scheduler._close_one(stale_contest))

        closed = await self.db.get_contest(contest.id)
        self.assertEqual(closed.status, "finished")
        self.assertEqual(await self.db.get_issued_accounts_count(), 1)
        self.assertEqual(await self.db.get_free_promo_count(), 0)
        self.assertTrue(any("PROMO20" in text for _, text, _ in bot.messages))

    async def test_tier_30_delivers_two_accounts_and_one_promo_once(self):
        bot = FakeBot()
        config = SimpleNamespace(ADMIN_IDS=[])
        scheduler = ContestSchedulerService(bot, self.db, config, manager=None)
        await self.db.add_accounts(["+100:session", "+200:session"], 10)
        await self.db.add_promo_codes(["PROMO30"], 10)
        contest = await self.db.create_contest(42, "-1001", 10, 1, "active")
        await self.db.update_contest_invite_count(contest.id, 30)

        self.assertTrue(await scheduler.close_contest(contest.id))
        self.assertFalse(await scheduler.close_contest(contest.id))

        self.assertEqual((await self.db.get_contest(contest.id)).status, "finished")
        self.assertEqual(await self.db.get_issued_accounts_count(), 2)
        self.assertEqual(await self.db.get_free_promo_count(), 0)
        for reward in ("+100", "+200", "PROMO30"):
            matching = [text for _, text, _ in bot.messages if reward in text]
            self.assertEqual(len(matching), 1)

    async def test_fallback_monitor_uses_numeric_channel_id_and_updates_count(self):
        contest1 = await self.db.create_contest(42, "-100123", 10, 7, "active")
        contest2 = await self.db.create_contest(43, "-100123", 10, 8, "active")
        await self.db.set_contest_piarflow(contest1.id, 30, "https://t.me/test/30")
        await self.db.set_contest_piarflow(contest2.id, 31, "https://t.me/test/31")

        def make_message(msg_id, participant_number, invite_count):
            button = SimpleNamespace(
                text=f"{participant_number} участников · {invite_count}"
            )
            row = SimpleNamespace(buttons=[button])
            return SimpleNamespace(
                id=msg_id,
                text="",
                message="",
                reply_markup=SimpleNamespace(rows=[row]),
            )

        class FakeClient:
            def __init__(self):
                self.channel_ref = None
                self.calls = 0

            async def get_messages(self, channel_ref, ids):
                self.calls += 1
                self.channel_ref = channel_ref
                self.ids = ids
                return [
                    make_message(30, 7, 14),
                    make_message(31, 8, 19),
                ]

        client = FakeClient()
        monitor = ContestMonitorService(
            self.db, issuer=None, config=SimpleNamespace()
        )
        await monitor.poll_active_contests(client)

        updated1 = await self.db.get_contest(contest1.id)
        updated2 = await self.db.get_contest(contest2.id)
        self.assertEqual(client.calls, 1)
        self.assertEqual(client.channel_ref, -100123)
        self.assertEqual(client.ids, [30, 31])
        self.assertEqual(updated1.invite_count, 14)
        self.assertEqual(updated2.invite_count, 19)

    async def test_fallback_monitor_returns_telegram_flood_cooldown(self):
        contest = await self.db.create_contest(42, "-100123", 10, 7, "active")
        await self.db.set_contest_piarflow(contest.id, 30, "https://t.me/test/30")

        class FloodedClient:
            async def get_messages(self, channel_ref, ids):
                raise FloodWaitError(None, 420)

        monitor = ContestMonitorService(
            self.db, issuer=None, config=SimpleNamespace()
        )

        cooldown = await monitor.poll_active_contests(FloodedClient())

        self.assertEqual(cooldown, 425)

    async def test_fallback_monitor_splits_large_contest_lists(self):
        contests = [
            SimpleNamespace(
                piarflow_msg_id=index,
                channel_id="-100123",
            )
            for index in range(1, 206)
        ]

        class BatchDb:
            async def get_active_contests(self):
                return contests

        class BatchClient:
            def __init__(self):
                self.batches = []

            async def get_messages(self, channel_ref, ids):
                self.batches.append((channel_ref, ids))
                return []

        client = BatchClient()
        monitor = ContestMonitorService(
            BatchDb(), issuer=None, config=SimpleNamespace()
        )

        self.assertEqual(await monitor.poll_active_contests(client), 0)
        self.assertEqual([len(ids) for _, ids in client.batches], [100, 100, 5])

    async def test_referral_reward_is_recovered_after_interrupted_close(self):
        referrer_id = 10
        await self.db.get_or_create_user(referrer_id, "referrer", "Referrer")
        for referee_id in (20, 21, 22):
            await self.db.get_or_create_user(
                referee_id, f"user{referee_id}", "Winner"
            )
            await self.db.create_referral(referrer_id, referee_id)
            contest = await self.db.create_contest(
                referee_id, "-1001", 5, referee_id, "active"
            )
            await self.db.set_contest_status(contest.id, "finished")
        await self.db.mark_referral_won(20)
        await self.db.mark_referral_won(21)
        await self.db.add_accounts(["+100:session"], 10)
        scheduler = ContestSchedulerService(
            FakeBot(),
            self.db,
            SimpleNamespace(ADMIN_IDS=[]),
            manager=None,
        )

        await scheduler._retry_pending_rewards()

        self.assertEqual(await self.db.count_won_referrals(referrer_id), 3)
        self.assertTrue(await self.db.has_referral_reward(referrer_id))

    async def test_default_tutorial_uses_threshold_placeholder(self):
        text = await self.db.get_setting("tutorial_text", "")
        self.assertIn("{invite_threshold}", text)


class UserbotManagerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_button_participant_number_is_exact(self):
        self.assertEqual(
            UserbotManager._button_participant_number("1 участник · 5"), 1
        )
        self.assertEqual(
            UserbotManager._button_participant_number("11 участников · 5"), 11
        )
        self.assertIsNone(
            UserbotManager._button_participant_number("итог: 1 участник")
        )

    async def test_click_button_prefers_exact_label(self):
        clicked = []

        class FakeMessage:
            reply_markup = SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        buttons=[
                            SimpleNamespace(text="10", data=b"ten"),
                            SimpleNamespace(text="1", data=b"one"),
                        ]
                    )
                ]
            )

            async def click(self, *, data):
                clicked.append(data)

        manager = UserbotManager(SimpleNamespace())

        self.assertTrue(await manager._click_button(FakeMessage(), "1"))
        self.assertEqual(clicked, [b"one"])

    async def test_existing_contest_scan_does_not_confuse_1_with_11(self):
        def message(msg_id, label):
            return SimpleNamespace(
                id=msg_id,
                reply_markup=SimpleNamespace(
                    rows=[
                        SimpleNamespace(
                            buttons=[SimpleNamespace(text=label)]
                        )
                    ]
                ),
            )

        class FakeClient:
            async def get_messages(self, channel_ref, limit):
                return [
                    message(11, "11 участников · 2"),
                    message(12, "1 участник · 3"),
                ]

        manager = UserbotManager(
            SimpleNamespace(CHANNEL_ID="-1001234567890", CHANNEL_USERNAME="")
        )
        manager._client = FakeClient()

        link = await manager._find_existing_contest_link(1)

        self.assertEqual(link, "https://t.me/c/1234567890/12")

    async def test_targeted_entity_warmup_does_not_block_startup(self):
        entity_started = asyncio.Event()
        requested_entities = []

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.connected = False
                self.flood_sleep_threshold = kwargs["flood_sleep_threshold"]

            async def connect(self):
                self.connected = True

            def is_connected(self):
                return self.connected

            async def is_user_authorized(self):
                return True

            async def get_me(self):
                return SimpleNamespace(id=42, username="tester")

            async def get_entity(self, target):
                requested_entities.append(target)
                entity_started.set()
                await asyncio.Event().wait()

            async def disconnect(self):
                self.connected = False

        config = SimpleNamespace(
            USERBOT_API_ID=1,
            USERBOT_API_HASH="hash",
            USERBOT_SESSION="session",
            MONITOR_USERBOT_SESSION="",
            CHANNEL_ID="",
            CHANNEL_USERNAME="",
        )

        from unittest.mock import patch

        with (
            patch("bot.userbot.manager.StringSession", side_effect=lambda value: value),
            patch("bot.userbot.manager.TelegramClient", FakeClient),
        ):
            manager = UserbotManager(config)
            await asyncio.wait_for(
                manager.start(SimpleNamespace(poll_active_contests=None)),
                timeout=0.1,
            )
            await asyncio.wait_for(entity_started.wait(), timeout=0.1)
            self.assertTrue(manager.is_connected)
            self.assertEqual(requested_entities, ["PiarFlowBot"])
            self.assertEqual(manager.client.flood_sleep_threshold, 300)
            await manager.stop()

    async def test_dedicated_monitor_client_is_used_for_channel_events(self):
        clients = []

        class FakeClient:
            def __init__(self, session, *args, **kwargs):
                self.session_name = session
                self.connected = False
                self.handlers = []
                clients.append(self)

            async def connect(self):
                self.connected = True

            def is_connected(self):
                return self.connected

            async def is_user_authorized(self):
                return True

            async def get_me(self):
                user_id = 1 if self.session_name == "creator" else 2
                return SimpleNamespace(id=user_id, username=f"user{user_id}")

            async def get_entity(self, target):
                return SimpleNamespace(id=100, username=target)

            def on(self, event):
                def decorator(handler):
                    self.handlers.append(handler)
                    return handler

                return decorator

            def remove_event_handler(self, handler):
                if handler in self.handlers:
                    self.handlers.remove(handler)

            async def disconnect(self):
                self.connected = False

        config = SimpleNamespace(
            USERBOT_API_ID=1,
            USERBOT_API_HASH="hash",
            USERBOT_SESSION="creator",
            MONITOR_USERBOT_SESSION="monitor",
            CHANNEL_ID="-100123",
            CHANNEL_USERNAME="channel",
        )

        from unittest.mock import patch

        with (
            patch("bot.userbot.manager.StringSession", side_effect=lambda value: value),
            patch("bot.userbot.manager.TelegramClient", FakeClient),
        ):
            manager = UserbotManager(config)
            await manager.start(SimpleNamespace(poll_active_contests=None))
            await asyncio.sleep(0)

            self.assertTrue(manager.is_connected)
            self.assertTrue(manager.has_dedicated_monitor)
            self.assertEqual(manager.client.session_name, "creator")
            self.assertEqual(manager.monitor_client.session_name, "monitor")
            self.assertEqual(len(clients[0].handlers), 0)
            self.assertEqual(len(clients[1].handlers), 2)
            await manager.stop()

    async def test_same_account_monitor_session_is_rejected(self):
        class FakeClient:
            def __init__(self, session, *args, **kwargs):
                self.session_name = session
                self.connected = False
                self.handlers = []

            async def connect(self):
                self.connected = True

            def is_connected(self):
                return self.connected

            async def is_user_authorized(self):
                return True

            async def get_me(self):
                return SimpleNamespace(id=1, username="same")

            async def get_entity(self, target):
                return SimpleNamespace(id=100, username=target)

            def on(self, event):
                def decorator(handler):
                    self.handlers.append(handler)
                    return handler

                return decorator

            def remove_event_handler(self, handler):
                if handler in self.handlers:
                    self.handlers.remove(handler)

            async def disconnect(self):
                self.connected = False

        config = SimpleNamespace(
            USERBOT_API_ID=1,
            USERBOT_API_HASH="hash",
            USERBOT_SESSION="creator",
            MONITOR_USERBOT_SESSION="same-account",
            CHANNEL_ID="-100123",
            CHANNEL_USERNAME="channel",
        )

        from unittest.mock import patch

        with (
            patch("bot.userbot.manager.StringSession", side_effect=lambda value: value),
            patch("bot.userbot.manager.TelegramClient", FakeClient),
        ):
            manager = UserbotManager(config)
            await manager.start(SimpleNamespace(poll_active_contests=None))
            await asyncio.sleep(0)

            self.assertFalse(manager.has_dedicated_monitor)
            self.assertIs(manager.monitor_client, manager.client)
            self.assertEqual(len(manager.client.handlers), 2)
            await manager.stop()


class MigrationTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_ads_table_is_rebuilt_without_losing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "legacy.db")
            conn = sqlite3.connect(path)
            conn.execute(
                """CREATE TABLE ads_items (
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       type TEXT NOT NULL,
                       name TEXT NOT NULL,
                       url TEXT NOT NULL,
                       created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                       text TEXT NOT NULL DEFAULT ''
                   )"""
            )
            conn.execute(
                "INSERT INTO ads_items (type, name, url, text) VALUES (?, ?, ?, ?)",
                ("project", "Legacy", "https://legacy.example", ""),
            )
            conn.commit()
            conn.close()

            db = Database(path)
            await db.init()
            try:
                item = await db.get_ads_item(1)
                self.assertEqual(item.text, "https://legacy.example")
                async with db._conn.execute("PRAGMA table_info(ads_items)") as cur:
                    columns = {row[1] for row in await cur.fetchall()}
                self.assertNotIn("url", columns)
                self.assertIn("text", columns)
            finally:
                await db.close()


class PureFunctionTestCase(unittest.TestCase):
    def test_progress_uses_invite_offset(self):
        text = _build_progress_text(15, offset=10)
        self.assertIn("5 чел.", text)
        self.assertIn("Ещё <b>5 чел.</b>", text)

    def test_piarflow_button_parser(self):
        self.assertEqual(_parse_button_stats("12 участник · 27"), (12, 27))
        self.assertEqual(_parse_button_stats("12 участника · 27"), (12, 27))
        self.assertEqual(_parse_button_stats("12 участников · 27"), (12, 27))
        self.assertEqual(_parse_button_stats("12 • 27"), (12, 27))
        self.assertIsNone(_parse_button_stats("без статистики"))

    def test_prepare_storage_migrates_legacy_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "legacy.db"
            target = root / "persistent" / "bot.db"
            sessions = root / "persistent" / "sessions"
            backups = root / "persistent" / "backups"

            conn = sqlite3.connect(source)
            conn.execute("CREATE TABLE marker (value TEXT)")
            conn.execute("INSERT INTO marker VALUES ('kept')")
            conn.commit()
            conn.close()

            from unittest.mock import patch

            with patch("bot.storage.LEGACY_DATABASE_PATH", source):
                migrated = prepare_storage(
                    str(target),
                    str(sessions),
                    str(backups),
                )

            self.assertTrue(migrated)
            self.assertTrue(sessions.is_dir())
            self.assertTrue(backups.is_dir())
            conn = sqlite3.connect(target)
            try:
                self.assertEqual(
                    conn.execute("SELECT value FROM marker").fetchone()[0],
                    "kept",
                )
            finally:
                conn.close()

    def test_prepare_storage_replaces_empty_target_with_legacy_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "legacy.db"
            target = root / "persistent" / "bot.db"
            target.parent.mkdir(parents=True)
            target.touch()
            conn = sqlite3.connect(source)
            conn.execute("CREATE TABLE marker (value TEXT)")
            conn.execute("INSERT INTO marker VALUES ('kept')")
            conn.commit()
            conn.close()

            from unittest.mock import patch

            with patch("bot.storage.LEGACY_DATABASE_PATH", source):
                self.assertTrue(
                    prepare_storage(
                        str(target),
                        str(root / "sessions"),
                        str(root / "backups"),
                    )
                )

            conn = sqlite3.connect(target)
            try:
                self.assertEqual(
                    conn.execute("SELECT value FROM marker").fetchone()[0],
                    "kept",
                )
            finally:
                conn.close()

    def test_config_rejects_non_finite_price_and_invalid_channel(self):
        config = Config()
        config.BOT_TOKEN = "123:token"
        config.USERBOT_API_ID = 0
        config.USERBOT_API_HASH = ""
        config.ACCOUNT_PRICE_USDT = "NaN"
        config.CHANNEL_ID = ""
        with self.assertRaisesRegex(RuntimeError, "finite"):
            config.validate()

        config.ACCOUNT_PRICE_USDT = "0.5"
        config.CHANNEL_ID = "4477541143"
        with self.assertRaisesRegex(RuntimeError, "supergroup/channel"):
            config.validate()

    def test_restricted_member_requires_is_member_flag(self):
        self.assertFalse(
            is_subscribed_member(SimpleNamespace(status="restricted"))
        )
        self.assertFalse(
            is_subscribed_member(
                SimpleNamespace(status="restricted", is_member=False)
            )
        )
        self.assertTrue(
            is_subscribed_member(
                SimpleNamespace(status="restricted", is_member=True)
            )
        )

    def test_scheduler_catches_up_but_does_not_launch_after_daytime_close(self):
        from datetime import datetime
        from bot.services.contest_scheduler import KYIV

        scheduler = ContestSchedulerService(
            FakeBot(),
            db=None,
            config=SimpleNamespace(ADMIN_IDS=[]),
            manager=None,
        )
        now = datetime(2026, 7, 29, 12, 30, tzinfo=KYIV)

        self.assertTrue(
            scheduler._should_fire(now, "09:00", "2026-07-29", "launch")
        )
        self.assertFalse(
            scheduler._launch_window_open(now, "09:00", "12:00")
        )
        self.assertTrue(
            scheduler._launch_window_open(now, "09:00", "21:00")
        )

    def test_bothost_data_dir_is_used_for_persistent_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env.pop("PERSISTENT_DATA_DIR", None)
            env.pop("DATABASE_PATH", None)
            env["DATA_DIR"] = tmp
            output = subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    "from bot.config import Config; print(Config.DATABASE_PATH)",
                ],
                cwd=Path(__file__).resolve().parent.parent,
                env=env,
                text=True,
            ).strip()
            self.assertEqual(Path(output), Path(tmp).resolve() / "bot.db")

    def test_userbot_session_accepts_bothost_assignment_format(self):
        env = os.environ.copy()
        env["USERBOT_SESSION"] = '"USERBOT_SESSION=test_session_value="'
        env["MONITOR_USERBOT_SESSION"] = (
            "'MONITOR_USERBOT_SESSION=monitor_session_value='"
        )
        output = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "from bot.config import Config; "
                "print(Config.USERBOT_SESSION); "
                "print(Config.MONITOR_USERBOT_SESSION)",
            ],
            cwd=Path(__file__).resolve().parent.parent,
            env=env,
            text=True,
        ).splitlines()
        self.assertEqual(output, ["test_session_value=", "monitor_session_value="])


if __name__ == "__main__":
    unittest.main()
