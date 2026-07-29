import asyncio
import logging
from pathlib import Path
import aiosqlite
from contextlib import asynccontextmanager
from typing import Optional
from .models import (
    SCHEMA, INDEXES, User, AccountPool, Contest, IssuedAccount,
    Purchase, Referral, PromoCode, AdsItem,
)

logger = logging.getLogger(__name__)


def _prepare_backup_destination(destination_path: str) -> None:
    Path(destination_path).resolve().parent.mkdir(parents=True, exist_ok=True)


class Database:
    def __init__(self, path: str) -> None:
        self._path = path
        self._conn: Optional[aiosqlite.Connection] = None
        self._account_lock = asyncio.Lock()
        self._contest_lock = asyncio.Lock()

    async def init(self) -> None:
        self._conn = await aiosqlite.connect(self._path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.execute("PRAGMA busy_timeout = 5000")
        # Older installations used a mandatory `url` column in ads_items.
        # Upgrade that table before applying the current schema so clean and
        # existing databases have the same shape.
        await self._migrate_ads_items()
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        for migration in (
            "ALTER TABLE contests ADD COLUMN launched_at DATETIME",
            "ALTER TABLE contests ADD COLUMN milestone_10 INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE contests ADD COLUMN milestone_20 INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE contests ADD COLUMN milestone_30 INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE contests ADD COLUMN invite_count_offset INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE issued_accounts ADD COLUMN reward_slot INTEGER",
            "ALTER TABLE issued_accounts ADD COLUMN delivered INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE promo_codes ADD COLUMN contest_id INTEGER REFERENCES contests(id)",
            "ALTER TABLE promo_codes ADD COLUMN delivered INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                await self._conn.execute(migration)
                await self._conn.commit()
            except Exception as exc:
                if "duplicate column name" not in str(exc).lower():
                    logger.warning("Migration skipped (%s): %s", migration[:60], exc)
        await self._conn.executescript(INDEXES)
        # Older default tutorial text contained a hard-coded threshold. Only
        # migrate the built-in template; administrator-written text is kept.
        await self._conn.execute(
            """UPDATE settings
               SET value = REPLACE(
                   value,
                   'Когда наберёшь 10 участников — аккаунт придёт автоматически',
                   'Когда наберёшь {invite_threshold} участников — аккаунт придёт автоматически'
               )
               WHERE key = 'tutorial_text'
                 AND value LIKE '📖 <b>Как получить аккаунт бесплатно:%'
                 AND value LIKE '%Когда наберёшь 10 участников — аккаунт придёт автоматически%'"""
        )
        duplicate_cleanup = await self._conn.execute(
            """UPDATE accounts_pool AS candidate
               SET status = 'duplicate'
               WHERE candidate.status = 'free'
                 AND EXISTS (
                     SELECT 1 FROM accounts_pool AS other
                      WHERE TRIM(
                                CASE
                                    WHEN INSTR(other.data, ':') > 0
                                    THEN SUBSTR(other.data, 1, INSTR(other.data, ':') - 1)
                                    ELSE other.data
                                END
                            ) = TRIM(
                                CASE
                                    WHEN INSTR(candidate.data, ':') > 0
                                    THEN SUBSTR(candidate.data, 1, INSTR(candidate.data, ':') - 1)
                                    ELSE candidate.data
                                END
                            )
                       AND other.id != candidate.id
                       AND (
                           other.status = 'issued'
                           OR (other.status = 'free' AND other.id < candidate.id)
                       )
                 )"""
        )
        if duplicate_cleanup.rowcount:
            logger.warning(
                "Disabled %d duplicate account pool entries",
                duplicate_cleanup.rowcount,
            )
        # delivered=2 means that a process reserved a Telegram delivery but
        # stopped before recording its result. A fresh process must retry it.
        await self._conn.execute(
            "UPDATE issued_accounts SET delivered = 0 WHERE delivered = 2"
        )
        await self._conn.execute(
            "UPDATE promo_codes SET delivered = 0 WHERE delivered = 2"
        )
        await self._conn.commit()

    async def _migrate_ads_items(self) -> None:
        async with self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ads_items'"
        ) as cur:
            exists = await cur.fetchone()
        if not exists:
            return

        async with self._conn.execute("PRAGMA table_info(ads_items)") as cur:
            columns = {row[1] for row in await cur.fetchall()}
        if "url" not in columns:
            return

        text_expr = (
            "CASE WHEN COALESCE(text, '') = '' THEN url ELSE text END"
            if "text" in columns
            else "url"
        )
        await self._conn.execute("BEGIN")
        try:
            await self._conn.execute(
                """CREATE TABLE ads_items_new (
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       type TEXT NOT NULL,
                       name TEXT NOT NULL,
                       text TEXT NOT NULL,
                       created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                   )"""
            )
            await self._conn.execute(
                f"""INSERT INTO ads_items_new (id, type, name, text, created_at)
                    SELECT id, type, name, {text_expr}, created_at FROM ads_items"""
            )
            await self._conn.execute("DROP TABLE ads_items")
            await self._conn.execute("ALTER TABLE ads_items_new RENAME TO ads_items")
            await self._conn.commit()
        except Exception:
            await self._conn.rollback()
            raise

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            self._conn = None

    async def backup_to(self, destination_path: str) -> None:
        """Create a consistent online backup, including committed WAL data."""
        await asyncio.to_thread(_prepare_backup_destination, destination_path)
        async with aiosqlite.connect(destination_path) as destination:
            await self._conn.backup(destination)

    @asynccontextmanager
    async def _transaction(self):
        """Use an isolated connection so unrelated commits cannot split a transaction."""
        conn = await aiosqlite.connect(self._path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA busy_timeout = 5000")
        await conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()

    # ── Users ──────────────────────────────────────────────────────────────

    async def get_or_create_user(
        self, tg_id: int, username: Optional[str], first_name: Optional[str]
    ) -> tuple[User, bool]:
        async with self._conn.execute(
            "SELECT * FROM users WHERE tg_id = ?", (tg_id,)
        ) as cur:
            row = await cur.fetchone()
        if row:
            if row["username"] != username or row["first_name"] != first_name:
                await self._conn.execute(
                    "UPDATE users SET username = ?, first_name = ? WHERE tg_id = ?",
                    (username, first_name, tg_id),
                )
                await self._conn.commit()
                async with self._conn.execute(
                    "SELECT * FROM users WHERE tg_id = ?", (tg_id,)
                ) as cur:
                    row = await cur.fetchone()
            return User(**dict(row)), False
        cur = await self._conn.execute(
            "INSERT OR IGNORE INTO users (tg_id, username, first_name) VALUES (?, ?, ?)",
            (tg_id, username, first_name),
        )
        await self._conn.commit()
        created = cur.rowcount == 1
        async with self._conn.execute(
            "SELECT * FROM users WHERE tg_id = ?", (tg_id,)
        ) as cur:
            row = await cur.fetchone()
        return User(**dict(row)), created

    async def get_all_users(self) -> list[User]:
        async with self._conn.execute("SELECT * FROM users ORDER BY id") as cur:
            return [User(**dict(r)) for r in await cur.fetchall()]

    async def get_user_by_tg_id(self, tg_id: int) -> Optional[User]:
        async with self._conn.execute(
            "SELECT * FROM users WHERE tg_id = ?", (tg_id,)
        ) as cur:
            row = await cur.fetchone()
            return User(**dict(row)) if row else None

    # ── Accounts pool ──────────────────────────────────────────────────────

    async def add_accounts(self, data_list: list[str], added_by: int) -> int:
        added = 0
        unique_data = list(dict.fromkeys(item.strip() for item in data_list if item.strip()))
        async with self._account_lock:
            for data in unique_data:
                phone = data.split(":", 1)[0].strip()
                cur = await self._conn.execute(
                    """INSERT INTO accounts_pool (data, added_by)
                       SELECT ?, ?
                       WHERE NOT EXISTS (
                           SELECT 1 FROM accounts_pool
                           WHERE TRIM(
                               CASE
                                   WHEN INSTR(data, ':') > 0
                                   THEN SUBSTR(data, 1, INSTR(data, ':') - 1)
                                   ELSE data
                               END
                           ) = ?
                       )""",
                    (data, added_by, phone),
                )
                added += cur.rowcount
            await self._conn.commit()
        return added

    async def get_account_by_id(self, pool_id: int) -> Optional[AccountPool]:
        async with self._conn.execute(
            "SELECT * FROM accounts_pool WHERE id = ?", (pool_id,)
        ) as cur:
            row = await cur.fetchone()
            return AccountPool(**dict(row)) if row else None

    async def get_free_accounts_count(self) -> int:
        async with self._conn.execute(
            "SELECT COUNT(*) FROM accounts_pool WHERE status = 'free'"
        ) as cur:
            return (await cur.fetchone())[0]

    async def get_issued_accounts_count(self) -> int:
        async with self._conn.execute(
            "SELECT COUNT(*) FROM accounts_pool WHERE status = 'issued'"
        ) as cur:
            return (await cur.fetchone())[0]

    async def get_issued_history(self, limit: int = 20) -> list[IssuedAccount]:
        async with self._conn.execute(
            "SELECT * FROM issued_accounts ORDER BY issued_at DESC LIMIT ?", (limit,)
        ) as cur:
            return [IssuedAccount(**dict(r)) for r in await cur.fetchall()]

    async def claim_free_account(self) -> Optional[AccountPool]:
        async with self._account_lock:
            account = await self._claim_free_account_unlocked()
            await self._conn.commit()
            return account

    async def _claim_free_account_unlocked(
        self, conn=None
    ) -> Optional[AccountPool]:
        conn = conn or self._conn
        async with conn.execute(
            """UPDATE accounts_pool SET status = 'issued'
               WHERE id = (
                   SELECT id FROM accounts_pool WHERE status = 'free' ORDER BY id LIMIT 1
               )
               RETURNING id, data, status, added_by, added_at"""
        ) as cur:
            row = await cur.fetchone()
        return AccountPool(**dict(row)) if row else None

    async def record_issued_account(
        self,
        pool_id: int,
        user_tg_id: int,
        user_username: Optional[str],
        contest_id: Optional[int],
        reward_slot: Optional[int] = None,
    ) -> None:
        await self._conn.execute(
            "INSERT INTO issued_accounts"
            " (pool_id, user_tg_id, user_username, contest_id, reward_slot)"
            " VALUES (?, ?, ?, ?, ?)",
            (pool_id, user_tg_id, user_username, contest_id, reward_slot),
        )
        await self._conn.commit()

    async def claim_account_for_user(
        self,
        user_tg_id: int,
        user_username: Optional[str],
        contest_id: Optional[int] = None,
    ) -> Optional[AccountPool]:
        """Atomically reserve a pool account and create its ownership record."""
        async with self._account_lock:
            async with self._transaction() as conn:
                account = await self._claim_free_account_unlocked(conn)
                if account is None:
                    return None
                await conn.execute(
                    """INSERT INTO issued_accounts
                       (pool_id, user_tg_id, user_username, contest_id)
                       VALUES (?, ?, ?, ?)""",
                    (
                        account.id,
                        user_tg_id,
                        user_username,
                        contest_id,
                    ),
                )
                return account

    async def is_account_issued_to(self, pool_id: int, user_tg_id: int) -> bool:
        async with self._conn.execute(
            "SELECT 1 FROM issued_accounts WHERE pool_id = ? AND user_tg_id = ? LIMIT 1",
            (pool_id, user_tg_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def mark_account_delivered(self, pool_id: int) -> None:
        await self.finish_account_delivery(pool_id, delivered=True)

    async def begin_account_delivery(
        self, pool_id: int, *, allow_redelivery: bool = False
    ) -> int | None:
        """Reserve one delivery and return the state that must be restored on failure."""
        async with self._conn.execute(
            """UPDATE issued_accounts
               SET delivered = 2
               WHERE pool_id = ? AND delivered = 0
               RETURNING delivered""",
            (pool_id,),
        ) as cur:
            row = await cur.fetchone()
        previous_state = 0 if row is not None else None
        if row is None and allow_redelivery:
            async with self._conn.execute(
                """UPDATE issued_accounts
                   SET delivered = 2
                   WHERE pool_id = ? AND delivered = 1
                   RETURNING delivered""",
                (pool_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                previous_state = 1
        await self._conn.commit()
        return previous_state

    async def finish_account_delivery(
        self,
        pool_id: int,
        *,
        delivered: bool,
        failure_state: int = 0,
    ) -> None:
        await self._conn.execute(
            "UPDATE issued_accounts SET delivered = ? WHERE pool_id = ?",
            (1 if delivered else failure_state, pool_id),
        )
        await self._conn.commit()

    async def fulfill_purchase(
        self,
        invoice_id: str,
        user_tg_id: int,
        user_username: Optional[str],
    ) -> tuple[str, Optional[AccountPool]]:
        """Atomically attach exactly one account to a paid invoice."""
        async with self._account_lock:
            async with self._transaction() as conn:
                async with conn.execute(
                    "SELECT * FROM purchases WHERE invoice_id = ? AND user_tg_id = ?",
                    (invoice_id, user_tg_id),
                ) as cur:
                    purchase = await cur.fetchone()
                if purchase is None:
                    return "invalid", None

                if purchase["status"] == "paid" and purchase["pool_id"] is not None:
                    async with conn.execute(
                        "SELECT * FROM accounts_pool WHERE id = ?", (purchase["pool_id"],)
                    ) as cur:
                        row = await cur.fetchone()
                    return "already_paid", AccountPool(**dict(row)) if row else None

                account = await self._claim_free_account_unlocked(conn)
                if account is None:
                    await conn.execute(
                        """UPDATE purchases
                           SET status = 'paid_pending_stock',
                               paid_at = COALESCE(paid_at, CURRENT_TIMESTAMP)
                           WHERE invoice_id = ? AND status != 'paid'""",
                        (invoice_id,),
                    )
                    return "no_stock", None

                await conn.execute(
                    """INSERT INTO issued_accounts
                       (pool_id, user_tg_id, user_username, contest_id, reward_slot)
                       VALUES (?, ?, ?, NULL, NULL)""",
                    (account.id, user_tg_id, user_username),
                )
                await conn.execute(
                    """UPDATE purchases
                       SET status = 'paid', pool_id = ?,
                           paid_at = COALESCE(paid_at, CURRENT_TIMESTAMP)
                       WHERE invoice_id = ?""",
                    (account.id, invoice_id),
                )
                return "issued", account

    async def claim_contest_reward_account(
        self,
        contest_id: int,
        reward_slot: int,
        user_tg_id: int,
        user_username: Optional[str],
    ) -> tuple[str, Optional[AccountPool]]:
        """Claim one stable account slot for a contest reward."""
        if reward_slot not in (1, 2):
            raise ValueError("reward_slot must be 1 or 2")
        async with self._account_lock:
            async with self._transaction() as conn:
                async with conn.execute(
                    """SELECT a.*, i.delivered AS reward_delivered FROM accounts_pool a
                       JOIN issued_accounts i ON i.pool_id = a.id
                       WHERE i.contest_id = ? AND i.reward_slot = ?""",
                    (contest_id, reward_slot),
                ) as cur:
                    row = await cur.fetchone()
                if row:
                    delivered = row["reward_delivered"]
                    account_data = {
                        key: row[key]
                        for key in ("id", "data", "status", "added_by", "added_at")
                    }
                    return (
                        "already_delivered" if delivered else "pending_delivery",
                        AccountPool(**account_data),
                    )

                account = await self._claim_free_account_unlocked(conn)
                if account is None:
                    return "no_stock", None
                await conn.execute(
                    """INSERT INTO issued_accounts
                       (pool_id, user_tg_id, user_username, contest_id, reward_slot)
                       VALUES (?, ?, ?, ?, ?)""",
                    (account.id, user_tg_id, user_username, contest_id, reward_slot),
                )
                return "pending_delivery", account

    async def claim_referral_reward_account(
        self, user_tg_id: int, user_username: Optional[str]
    ) -> tuple[str, Optional[AccountPool]]:
        """Create/retry a referral reward without ever issuing it twice."""
        async with self._account_lock:
            async with self._transaction() as conn:
                async with conn.execute(
                    "SELECT pool_id FROM referral_rewards WHERE user_tg_id = ?",
                    (user_tg_id,),
                ) as cur:
                    reward = await cur.fetchone()
                if reward and reward["pool_id"] is not None:
                    async with conn.execute(
                        """SELECT a.*, i.delivered AS reward_delivered
                           FROM accounts_pool a
                           JOIN issued_accounts i ON i.pool_id = a.id
                           WHERE a.id = ?""",
                        (reward["pool_id"],),
                    ) as cur:
                        row = await cur.fetchone()
                    account_data = (
                        {
                            key: row[key]
                            for key in ("id", "data", "status", "added_by", "added_at")
                        }
                        if row
                        else None
                    )
                    return (
                        (
                            "already_delivered"
                            if row and row["reward_delivered"]
                            else "pending_delivery"
                        ),
                        AccountPool(**account_data) if account_data else None,
                    )

                if reward is None:
                    await conn.execute(
                        "INSERT INTO referral_rewards (user_tg_id, pool_id) VALUES (?, NULL)",
                        (user_tg_id,),
                    )

                account = await self._claim_free_account_unlocked(conn)
                if account is None:
                    return "no_stock", None
                await conn.execute(
                    "UPDATE referral_rewards SET pool_id = ? WHERE user_tg_id = ?",
                    (account.id, user_tg_id),
                )
                await conn.execute(
                    """INSERT INTO issued_accounts
                       (pool_id, user_tg_id, user_username, contest_id, reward_slot)
                       VALUES (?, ?, ?, NULL, NULL)""",
                    (account.id, user_tg_id, user_username),
                )
                return "pending_delivery", account

    async def is_account_recipient(self, tg_id: int) -> bool:
        async with self._conn.execute(
            "SELECT 1 FROM issued_accounts WHERE user_tg_id = ? LIMIT 1", (tg_id,)
        ) as cur:
            return await cur.fetchone() is not None

    # ── Contests ───────────────────────────────────────────────────────────

    async def get_next_participant_number(self) -> int:
        async with self._conn.execute("SELECT COUNT(*) FROM contests") as cur:
            return (await cur.fetchone())[0] + 1

    async def create_contest(
        self,
        owner_tg_id: int,
        channel_id: str,
        threshold: int,
        participant_number: int,
        status: str = "pending",
    ) -> Contest:
        async with self._contest_lock:
            async with self._conn.execute(
                """SELECT * FROM contests
                   WHERE owner_tg_id = ?
                     AND status IN ('pending', 'active', 'reward_pending')
                   ORDER BY id DESC LIMIT 1""",
                (owner_tg_id,),
            ) as cur:
                existing = await cur.fetchone()
            if existing:
                return Contest(**dict(existing))

            async with self._conn.execute(
                "SELECT COALESCE(MAX(participant_number), 0) + 1 FROM contests"
            ) as cur:
                next_number = (await cur.fetchone())[0]
            participant_number = max(participant_number, next_number)
            cur = await self._conn.execute(
                "INSERT INTO contests"
                " (owner_tg_id, channel_id, invite_threshold, participant_number, status)"
                " VALUES (?, ?, ?, ?, ?)",
                (owner_tg_id, channel_id, threshold, participant_number, status),
            )
            await self._conn.commit()
            async with self._conn.execute(
                "SELECT * FROM contests WHERE id = ?", (cur.lastrowid,)
            ) as cur:
                return Contest(**dict(await cur.fetchone()))

    async def set_contest_piarflow(
        self, contest_id: int, msg_id: Optional[int], link: Optional[str]
    ) -> None:
        await self._conn.execute(
            "UPDATE contests SET piarflow_msg_id = ?, piarflow_link = ?,"
            " status = 'active', launched_at = CURRENT_TIMESTAMP WHERE id = ?",
            (msg_id, link, contest_id),
        )
        await self._conn.commit()

    async def update_contest_invite_count(self, contest_id: int, count: int) -> Contest:
        await self._conn.execute(
            """UPDATE contests SET invite_count = ?
               WHERE id = ? AND status = 'active'""",
            (max(0, count), contest_id),
        )
        await self._conn.commit()
        async with self._conn.execute(
            "SELECT * FROM contests WHERE id = ?", (contest_id,)
        ) as cur:
            row = await cur.fetchone()
            if row is None:
                raise ValueError(f"contest {contest_id} does not exist")
            return Contest(**dict(row))

    async def begin_contest_close(
        self, contest_id: int
    ) -> Optional[tuple[Contest, bool]]:
        """Atomically freeze an active contest counter before reward calculation."""
        async with self._transaction() as conn:
            async with conn.execute(
                "SELECT * FROM contests WHERE id = ?", (contest_id,)
            ) as cur:
                row = await cur.fetchone()
            if row is None or row["status"] not in {
                "active",
                "reward_pending",
            }:
                return None
            first_attempt = row["status"] == "active"
            if first_attempt:
                await conn.execute(
                    """UPDATE contests SET status = 'reward_pending'
                       WHERE id = ? AND status = 'active'""",
                    (contest_id,),
                )
                async with conn.execute(
                    "SELECT * FROM contests WHERE id = ?", (contest_id,)
                ) as cur:
                    row = await cur.fetchone()
            return Contest(**dict(row)), first_attempt

    async def mark_contest_account_issued(self, contest_id: int) -> None:
        await self._conn.execute(
            "UPDATE contests SET status = 'finished', finished_at = CURRENT_TIMESTAMP"
            " WHERE id = ?",
            (contest_id,),
        )
        await self._conn.commit()

    async def set_contest_participant_number(self, contest_id: int, num: int) -> None:
        await self._conn.execute(
            "UPDATE contests SET participant_number = ? WHERE id = ?", (num, contest_id)
        )
        await self._conn.commit()

    async def set_contest_invite_offset(self, contest_id: int, offset: int) -> None:
        await self._conn.execute(
            "UPDATE contests SET invite_count_offset = ? WHERE id = ?", (offset, contest_id)
        )
        await self._conn.commit()

    async def set_contest_milestone(self, contest_id: int, milestone: int) -> None:
        if milestone not in (10, 20, 30):
            raise ValueError("milestone must be 10, 20, or 30")
        col = f"milestone_{milestone}"
        await self._conn.execute(
            f"UPDATE contests SET {col} = 1 WHERE id = ?", (contest_id,)
        )
        await self._conn.commit()

    async def get_active_contests(self) -> list[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE status = 'active' ORDER BY id"
        ) as cur:
            return [Contest(**dict(r)) for r in await cur.fetchall()]

    async def get_reward_pending_contests(self) -> list[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE status = 'reward_pending' ORDER BY id"
        ) as cur:
            return [Contest(**dict(r)) for r in await cur.fetchall()]

    async def get_pending_contests(self) -> list[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE status = 'pending' ORDER BY id"
        ) as cur:
            return [Contest(**dict(r)) for r in await cur.fetchall()]

    async def get_all_contests(self) -> list[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests ORDER BY id DESC"
        ) as cur:
            return [Contest(**dict(r)) for r in await cur.fetchall()]

    async def get_contest(self, contest_id: int) -> Optional[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE id = ?", (contest_id,)
        ) as cur:
            row = await cur.fetchone()
            return Contest(**dict(row)) if row else None

    async def get_user_active_contest(self, user_tg_id: int) -> Optional[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE owner_tg_id = ? AND status = 'active' LIMIT 1",
            (user_tg_id,),
        ) as cur:
            row = await cur.fetchone()
            return Contest(**dict(row)) if row else None

    async def get_user_current_contest(self, user_tg_id: int) -> Optional[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE owner_tg_id = ?"
            " AND status IN ('pending', 'active', 'reward_pending')"
            " ORDER BY id DESC LIMIT 1",
            (user_tg_id,),
        ) as cur:
            row = await cur.fetchone()
            return Contest(**dict(row)) if row else None

    async def get_user_last_contest(self, user_tg_id: int) -> Optional[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE owner_tg_id = ? ORDER BY id DESC LIMIT 1",
            (user_tg_id,),
        ) as cur:
            row = await cur.fetchone()
            return Contest(**dict(row)) if row else None

    async def get_contest_by_piarflow_msg(self, msg_id: int) -> Optional[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE piarflow_msg_id = ? AND status = 'active'",
            (msg_id,),
        ) as cur:
            row = await cur.fetchone()
            return Contest(**dict(row)) if row else None

    async def get_contest_by_participant_number(self, num: int) -> Optional[Contest]:
        async with self._conn.execute(
            "SELECT * FROM contests WHERE participant_number = ? AND status = 'active'",
            (num,),
        ) as cur:
            row = await cur.fetchone()
            return Contest(**dict(row)) if row else None

    async def set_contest_status(self, contest_id: int, status: str) -> None:
        await self._conn.execute(
            "UPDATE contests SET status = ?,"
            " finished_at = CASE WHEN ? IN ('finished', 'expired') THEN CURRENT_TIMESTAMP ELSE NULL END"
            " WHERE id = ?",
            (status, status, contest_id),
        )
        await self._conn.commit()

    # ── Purchases ──────────────────────────────────────────────────────────

    async def create_purchase(self, user_tg_id: int, invoice_id: str, amount: str) -> Purchase:
        await self._conn.execute(
            "INSERT INTO purchases (user_tg_id, invoice_id, amount) VALUES (?, ?, ?)",
            (user_tg_id, invoice_id, amount),
        )
        await self._conn.commit()
        async with self._conn.execute(
            "SELECT * FROM purchases WHERE invoice_id = ?", (invoice_id,)
        ) as cur:
            return Purchase(**dict(await cur.fetchone()))

    async def get_purchase_by_invoice(self, invoice_id: str) -> Optional[Purchase]:
        async with self._conn.execute(
            "SELECT * FROM purchases WHERE invoice_id = ?", (invoice_id,)
        ) as cur:
            row = await cur.fetchone()
            return Purchase(**dict(row)) if row else None

    async def get_pending_purchase(self, user_tg_id: int) -> Optional[Purchase]:
        async with self._conn.execute(
            "SELECT * FROM purchases WHERE user_tg_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (user_tg_id,),
        ) as cur:
            row = await cur.fetchone()
            return Purchase(**dict(row)) if row else None

    async def get_purchase_awaiting_stock(
        self, user_tg_id: int
    ) -> Optional[Purchase]:
        async with self._conn.execute(
            """SELECT * FROM purchases
               WHERE user_tg_id = ? AND status = 'paid_pending_stock'
               ORDER BY id DESC LIMIT 1""",
            (user_tg_id,),
        ) as cur:
            row = await cur.fetchone()
            return Purchase(**dict(row)) if row else None

    async def mark_purchase_paid(self, invoice_id: str, pool_id: int) -> None:
        await self._conn.execute(
            "UPDATE purchases SET status = 'paid', pool_id = ?, paid_at = CURRENT_TIMESTAMP"
            " WHERE invoice_id = ?",
            (pool_id, invoice_id),
        )
        await self._conn.commit()

    async def mark_purchase_awaiting_stock(self, invoice_id: str) -> None:
        await self._conn.execute(
            """UPDATE purchases SET status = 'paid_pending_stock'
               WHERE invoice_id = ? AND status != 'paid'""",
            (invoice_id,),
        )
        await self._conn.commit()

    async def get_pending_purchase_deliveries(self) -> list[Purchase]:
        async with self._conn.execute(
            """SELECT p.* FROM purchases p
               LEFT JOIN issued_accounts i ON i.pool_id = p.pool_id
               WHERE p.status = 'paid_pending_stock'
                  OR (p.status = 'paid' AND COALESCE(i.delivered, 0) = 0)
               ORDER BY p.id"""
        ) as cur:
            return [Purchase(**dict(row)) for row in await cur.fetchall()]

    async def cancel_pending_purchases(self, user_tg_id: int) -> None:
        await self._conn.execute(
            "UPDATE purchases SET status = 'cancelled' WHERE user_tg_id = ? AND status = 'pending'",
            (user_tg_id,),
        )
        await self._conn.commit()

    # ── Referrals ──────────────────────────────────────────────────────────

    async def get_referral_by_referee(self, referee_tg_id: int) -> Optional[Referral]:
        async with self._conn.execute(
            "SELECT * FROM referrals WHERE referee_tg_id = ?", (referee_tg_id,)
        ) as cur:
            row = await cur.fetchone()
            return Referral(**dict(row)) if row else None

    async def create_referral(
        self, referrer_tg_id: int, referee_tg_id: int
    ) -> bool:
        cur = await self._conn.execute(
            "INSERT OR IGNORE INTO referrals (referrer_tg_id, referee_tg_id) VALUES (?, ?)",
            (referrer_tg_id, referee_tg_id),
        )
        await self._conn.commit()
        return cur.rowcount == 1

    async def mark_referral_won(self, referee_tg_id: int) -> None:
        await self._conn.execute(
            "UPDATE referrals SET won = 1 WHERE referee_tg_id = ?", (referee_tg_id,)
        )
        await self._conn.commit()

    async def count_won_referrals(self, referrer_tg_id: int) -> int:
        async with self._conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_tg_id = ? AND won = 1",
            (referrer_tg_id,),
        ) as cur:
            return (await cur.fetchone())[0]

    async def count_all_referrals(self, referrer_tg_id: int) -> int:
        async with self._conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_tg_id = ?",
            (referrer_tg_id,),
        ) as cur:
            return (await cur.fetchone())[0]

    async def has_referral_reward(self, user_tg_id: int) -> bool:
        async with self._conn.execute(
            """SELECT 1 FROM referral_rewards r
               JOIN issued_accounts i ON i.pool_id = r.pool_id
               WHERE r.user_tg_id = ? AND i.delivered = 1 LIMIT 1""",
            (user_tg_id,),
        ) as cur:
            return await cur.fetchone() is not None

    async def get_pending_referral_reward_user_ids(self) -> list[int]:
        async with self._conn.execute(
            """SELECT r.user_tg_id FROM referral_rewards r
               LEFT JOIN issued_accounts i ON i.pool_id = r.pool_id
               WHERE r.pool_id IS NULL OR COALESCE(i.delivered, 0) = 0
               ORDER BY r.id"""
        ) as cur:
            return [row[0] for row in await cur.fetchall()]

    async def get_unprocessed_winning_referee_ids(self) -> list[int]:
        """Find finished contest owners whose referral win was not recorded."""
        async with self._conn.execute(
            """SELECT DISTINCT r.referee_tg_id
               FROM referrals r
               JOIN contests c ON c.owner_tg_id = r.referee_tg_id
               WHERE r.won = 0 AND c.status = 'finished'
               ORDER BY r.id"""
        ) as cur:
            return [row[0] for row in await cur.fetchall()]

    async def get_eligible_referral_reward_user_ids(self) -> list[int]:
        """Find referrers who reached three wins but have no reward row."""
        async with self._conn.execute(
            """SELECT r.referrer_tg_id
               FROM referrals r
               LEFT JOIN referral_rewards rr
                 ON rr.user_tg_id = r.referrer_tg_id
               GROUP BY r.referrer_tg_id, rr.id
               HAVING SUM(CASE WHEN r.won = 1 THEN 1 ELSE 0 END) >= 3
                  AND rr.id IS NULL
               ORDER BY MIN(r.id)"""
        ) as cur:
            return [row[0] for row in await cur.fetchall()]

    async def create_referral_reward(self, user_tg_id: int, pool_id: Optional[int]) -> None:
        await self._conn.execute(
            "INSERT OR IGNORE INTO referral_rewards (user_tg_id, pool_id) VALUES (?, ?)",
            (user_tg_id, pool_id),
        )
        await self._conn.commit()

    # ── Promo codes ────────────────────────────────────────────────────────

    async def add_promo_codes(self, codes: list[str], added_by: int) -> int:
        added = 0
        unique_codes = list(
            dict.fromkeys(code.strip() for code in codes if code.strip())
        )
        for code in unique_codes:
            cur = await self._conn.execute(
                "INSERT OR IGNORE INTO promo_codes (code, added_by) VALUES (?, ?)",
                (code, added_by),
            )
            if cur.rowcount == 1:
                added += 1
        await self._conn.commit()
        return added

    async def claim_free_promo(self) -> Optional[PromoCode]:
        async with self._conn.execute(
            """UPDATE promo_codes SET status = 'issued', issued_at = CURRENT_TIMESTAMP
               WHERE id = (
                   SELECT id FROM promo_codes WHERE status = 'free' ORDER BY id LIMIT 1
               )
               RETURNING *"""
        ) as cur:
            row = await cur.fetchone()
        await self._conn.commit()
        return PromoCode(**dict(row)) if row else None

    async def mark_promo_issued_to(self, promo_id: int, user_tg_id: int) -> None:
        await self._conn.execute(
            "UPDATE promo_codes SET issued_to = ? WHERE id = ?", (user_tg_id, promo_id)
        )
        await self._conn.commit()

    async def claim_contest_reward_promo(
        self, contest_id: int, user_tg_id: int
    ) -> tuple[str, Optional[PromoCode]]:
        async with self._account_lock:
            async with self._transaction() as conn:
                async with conn.execute(
                    "SELECT * FROM promo_codes WHERE contest_id = ?", (contest_id,)
                ) as cur:
                    row = await cur.fetchone()
                if row:
                    return (
                        "already_delivered" if row["delivered"] else "pending_delivery",
                        PromoCode(**dict(row)),
                    )

                async with conn.execute(
                    """UPDATE promo_codes
                       SET status = 'issued', issued_at = CURRENT_TIMESTAMP,
                           issued_to = ?, contest_id = ?
                       WHERE id = (
                           SELECT id FROM promo_codes
                           WHERE status = 'free' ORDER BY id LIMIT 1
                       )
                       RETURNING *""",
                    (user_tg_id, contest_id),
                ) as cur:
                    row = await cur.fetchone()
                if row is None:
                    return "no_stock", None
                return "pending_delivery", PromoCode(**dict(row))

    async def mark_promo_delivered(self, promo_id: int) -> None:
        await self.finish_promo_delivery(promo_id, delivered=True)

    async def begin_promo_delivery(self, promo_id: int) -> bool:
        """Reserve one promo delivery so concurrent retries cannot duplicate it."""
        async with self._conn.execute(
            """UPDATE promo_codes
               SET delivered = 2
               WHERE id = ? AND delivered = 0
               RETURNING id""",
            (promo_id,),
        ) as cur:
            reserved = await cur.fetchone() is not None
        await self._conn.commit()
        return reserved

    async def finish_promo_delivery(
        self, promo_id: int, *, delivered: bool
    ) -> None:
        await self._conn.execute(
            "UPDATE promo_codes SET delivered = ? WHERE id = ?",
            (1 if delivered else 0, promo_id),
        )
        await self._conn.commit()

    async def get_free_promo_count(self) -> int:
        async with self._conn.execute(
            "SELECT COUNT(*) FROM promo_codes WHERE status = 'free'"
        ) as cur:
            return (await cur.fetchone())[0]

    async def get_all_promos(self, limit: int = 50) -> list[PromoCode]:
        async with self._conn.execute(
            "SELECT * FROM promo_codes ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            return [PromoCode(**dict(r)) for r in await cur.fetchall()]

    # ── Settings ───────────────────────────────────────────────────────────

    async def get_setting(self, key: str, default: str = "") -> str:
        async with self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self._conn.commit()

    # ── Ads items ──────────────────────────────────────────────────────────

    async def get_ads_items(self, type: str = None) -> list[AdsItem]:
        if type:
            async with self._conn.execute(
                "SELECT id, type, name, text, created_at FROM ads_items WHERE type = ? ORDER BY id", (type,)
            ) as cur:
                return [AdsItem(**dict(r)) for r in await cur.fetchall()]
        async with self._conn.execute(
            "SELECT id, type, name, text, created_at FROM ads_items ORDER BY id"
        ) as cur:
            return [AdsItem(**dict(r)) for r in await cur.fetchall()]

    async def get_ads_item(self, item_id: int):
        async with self._conn.execute(
            "SELECT id, type, name, text, created_at FROM ads_items WHERE id = ?", (item_id,)
        ) as cur:
            r = await cur.fetchone()
            return AdsItem(**dict(r)) if r else None

    async def add_ads_item(self, type: str, name: str, text: str) -> AdsItem:
        cur = await self._conn.execute(
            "INSERT INTO ads_items (type, name, text) VALUES (?, ?, ?)", (type, name, text)
        )
        await self._conn.commit()
        async with self._conn.execute(
            "SELECT id, type, name, text, created_at FROM ads_items WHERE id = ?",
            (cur.lastrowid,),
        ) as cur:
            return AdsItem(**dict(await cur.fetchone()))

    async def delete_ads_item(self, item_id: int) -> None:
        await self._conn.execute("DELETE FROM ads_items WHERE id = ?", (item_id,))
        await self._conn.commit()

    # ── Admin logs ─────────────────────────────────────────────────────────

    async def add_log(
        self, action: str, details: Optional[str] = None, admin_tg_id: Optional[int] = None
    ) -> None:
        await self._conn.execute(
            "INSERT INTO admin_logs (action, details, admin_tg_id) VALUES (?, ?, ?)",
            (action, details, admin_tg_id),
        )
        await self._conn.commit()

    async def get_logs(self, limit: int = 30) -> list[dict]:
        async with self._conn.execute(
            "SELECT * FROM admin_logs ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
