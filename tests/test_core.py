import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bot.database.db import Database
from bot.handlers.user import _build_progress_text
from bot.services.contest_monitor import ContestMonitorService, _parse_button_stats
from bot.services.contest_scheduler import ContestSchedulerService


class FakeBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))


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

    async def test_paid_purchase_waits_for_stock_and_is_discoverable_for_retry(self):
        await self.db.create_purchase(42, "invoice-waiting", "0.5")
        await self.db.mark_purchase_awaiting_stock("invoice-waiting")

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
        contest = await self.db.create_contest(42, "-100123", 10, 7, "active")
        await self.db.set_contest_piarflow(contest.id, 30, "https://t.me/test/30")

        button = SimpleNamespace(text="7 участников · 14")
        row = SimpleNamespace(buttons=[button])
        message = SimpleNamespace(
            id=30,
            text="",
            message="",
            reply_markup=SimpleNamespace(rows=[row]),
        )

        class FakeClient:
            def __init__(self):
                self.channel_ref = None

            async def get_messages(self, channel_ref, ids):
                self.channel_ref = channel_ref
                self.ids = ids
                return [message]

        client = FakeClient()
        monitor = ContestMonitorService(
            self.db, issuer=None, config=SimpleNamespace()
        )
        await monitor.poll_active_contests(client)

        updated = await self.db.get_contest(contest.id)
        self.assertEqual(client.channel_ref, -100123)
        self.assertEqual(client.ids, [30])
        self.assertEqual(updated.invite_count, 14)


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


if __name__ == "__main__":
    unittest.main()
