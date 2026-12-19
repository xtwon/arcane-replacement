from datetime import datetime, timedelta, timezone
import math
import os
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import aiosqlite

DEFAULT_GUILD_ID = 782112227469033483
DEFAULT_XP_CHANNELS = [
    1273859641750716416,
    1272730007055368234,
    1279209121802879007,
]

try:
    EASTERN_TZ = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    EASTERN_TZ = timezone(timedelta(hours=-5))


def _cycle_start_date(dt: Optional[datetime] = None) -> datetime:
    """Returns the Friday date that started the active Friday 8:30 PM ET week."""
    now_et = (dt or datetime.now(EASTERN_TZ)).astimezone(EASTERN_TZ)
    days_since_fri = (now_et.weekday() - 4) % 7
    if days_since_fri == 0 and (now_et.hour, now_et.minute) < (20, 30):
        days_since_fri = 7
    return now_et - timedelta(days=days_since_fri)


def current_week_key(dt: Optional[datetime] = None) -> str:
    """Week key anchored to Friday 8:30 PM ET (e.g. '2026-12-04')."""
    return _cycle_start_date(dt).strftime("%Y-%m-%d")


def previous_week_key(dt: Optional[datetime] = None) -> str:
    """Week key for the 7-day cycle that just finished."""
    return (_cycle_start_date(dt) - timedelta(days=7)).strftime("%Y-%m-%d")


def xp_for_level(level: int) -> int:
    """Arcane's standard total XP curve: 50L^2 + 25L."""
    if level <= 0:
        return 0
    return 50 * level * level + 25 * level


def level_from_xp(xp: int) -> int:
    """Exact inverse of 50L^2 + 25L using integer square root."""
    if xp <= 0:
        return 0
    level = (-25 + math.isqrt(625 + 200 * xp)) // 100
    while xp_for_level(level + 1) <= xp:
        level += 1
    while level > 0 and xp_for_level(level) > xp:
        level -= 1
    return level


def clamp_xp_for_level(level: int, xp: int) -> int:
    """Keeps rounded Arcane web values inside the user's recorded level."""
    floor_xp = xp_for_level(level)
    ceil_xp = xp_for_level(level + 1) - 1
    return max(floor_xp, min(xp, ceil_xp))


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = await aiosqlite.connect(self.db_path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL;")
        await self._init_tables()
        await self._migrate_tables()
        await self._seed_default_channels()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    async def _init_tables(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT DEFAULT 'unknown',
                xp INTEGER NOT NULL DEFAULT 0,
                text_xp INTEGER NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 0,
                messages INTEGER NOT NULL DEFAULT 0,
                voice_minutes INTEGER NOT NULL DEFAULT 0,
                reactions INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE INDEX IF NOT EXISTS idx_users_guild_xp
            ON users (guild_id, xp DESC);

            CREATE TABLE IF NOT EXISTS weekly_stats (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                week_key TEXT NOT NULL,
                xp INTEGER NOT NULL DEFAULT 0,
                text_xp INTEGER NOT NULL DEFAULT 0,
                voice_minutes INTEGER NOT NULL DEFAULT 0,
                messages INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, week_key)
            );

            CREATE INDEX IF NOT EXISTS idx_weekly_guild_week_xp
            ON weekly_stats (guild_id, week_key, xp DESC);

            CREATE TABLE IF NOT EXISTS role_rewards (
                guild_id INTEGER NOT NULL,
                level INTEGER NOT NULL,
                role_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, level)
            );

            CREATE TABLE IF NOT EXISTS xp_channels (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            );

            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                levelup_channel_id INTEGER,
                weekly_channel_id INTEGER,
                last_weekly_post_key TEXT,
                reward_mode TEXT NOT NULL DEFAULT 'stack',
                channel_mode TEXT NOT NULL DEFAULT 'allowlist',
                channels_seeded INTEGER NOT NULL DEFAULT 0,
                base_msg_xp INTEGER NOT NULL DEFAULT 10,
                xp_per_word INTEGER NOT NULL DEFAULT 4,
                max_word_bonus INTEGER NOT NULL DEFAULT 25,
                image_xp INTEGER NOT NULL DEFAULT 20,
                image_cooldown INTEGER NOT NULL DEFAULT 60,
                convo_bonus_xp INTEGER NOT NULL DEFAULT 10,
                msg_cooldown INTEGER NOT NULL DEFAULT 20,
                reaction_xp INTEGER NOT NULL DEFAULT 25,
                reaction_cooldown INTEGER NOT NULL DEFAULT 300,
                voice_xp_per_min INTEGER NOT NULL DEFAULT 3,
                voice_min_users INTEGER NOT NULL DEFAULT 2
            );

            CREATE TABLE IF NOT EXISTS wrapped_2026 (
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                msg_count_2026    INTEGER NOT NULL DEFAULT 0,
                top_channel_id    INTEGER,
                top_channel_pct   INTEGER NOT NULL DEFAULT 0,
                top_word          TEXT,
                top_word_count    INTEGER NOT NULL DEFAULT 0,
                top_emoji         TEXT,
                top_emoji_count   INTEGER NOT NULL DEFAULT 0,
                top_reply_id      INTEGER,
                top_reply_count   INTEGER NOT NULL DEFAULT 0,
                peak_hour         INTEGER,
                busiest_day       TEXT,
                busiest_day_count INTEGER NOT NULL DEFAULT 0,
                longest_streak    INTEGER NOT NULL DEFAULT 0,
                images_sent       INTEGER NOT NULL DEFAULT 0,
                smashes_caught    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            );
            """
        )
        await self.conn.commit()

    async def _migrate_tables(self) -> None:
        user_cols = await self._get_columns("users")
        if "reactions" not in user_cols:
            await self.conn.execute(
                "ALTER TABLE users ADD COLUMN reactions INTEGER NOT NULL DEFAULT 0"
            )
        if "text_xp" not in user_cols:
            await self.conn.execute(
                "ALTER TABLE users ADD COLUMN text_xp INTEGER NOT NULL DEFAULT 0"
            )
            await self.conn.execute(
                """
                UPDATE users
                SET text_xp = MAX(
                    0,
                    xp - voice_minutes * COALESCE(
                        (SELECT voice_xp_per_min FROM guild_settings WHERE guild_settings.guild_id = users.guild_id),
                        3
                    )
                )
                """
            )

        settings_cols = await self._get_columns("guild_settings")
        new_settings_cols = {
            "weekly_channel_id": "INTEGER",
            "last_weekly_post_key": "TEXT",
            "channel_mode": "TEXT NOT NULL DEFAULT 'allowlist'",
            "channels_seeded": "INTEGER NOT NULL DEFAULT 0",
            "base_msg_xp": "INTEGER NOT NULL DEFAULT 10",
            "xp_per_word": "INTEGER NOT NULL DEFAULT 4",
            "max_word_bonus": "INTEGER NOT NULL DEFAULT 25",
            "image_xp": "INTEGER NOT NULL DEFAULT 20",
            "image_cooldown": "INTEGER NOT NULL DEFAULT 60",
            "convo_bonus_xp": "INTEGER NOT NULL DEFAULT 10",
            "reaction_xp": "INTEGER NOT NULL DEFAULT 25",
            "reaction_cooldown": "INTEGER NOT NULL DEFAULT 300",
        }
        for col, definition in new_settings_cols.items():
            if col not in settings_cols:
                await self.conn.execute(
                    f"ALTER TABLE guild_settings ADD COLUMN {col} {definition}"
                )

        # Carry over any existing ISO-week rows from this week into the Friday-anchored key
        old_iso_key = datetime.now(timezone.utc).strftime("%G-W%V")
        new_wk = current_week_key()
        await self.conn.execute(
            "UPDATE OR IGNORE weekly_stats SET week_key = ? WHERE week_key = ?",
            (new_wk, old_iso_key),
        )
        await self.conn.commit()

    async def _get_columns(self, table: str) -> set[str]:
        async with self.conn.execute(f"PRAGMA table_info({table})") as cur:
            return {row["name"] for row in await cur.fetchall()}

    async def _seed_default_channels(self) -> None:
        settings = await self.get_settings(DEFAULT_GUILD_ID)
        if not settings["channels_seeded"]:
            for cid in DEFAULT_XP_CHANNELS:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO xp_channels (guild_id, channel_id) VALUES (?, ?)",
                    (DEFAULT_GUILD_ID, cid),
                )
            await self.conn.execute(
                "UPDATE guild_settings SET channels_seeded = 1, msg_cooldown = 20 WHERE guild_id = ?",
                (DEFAULT_GUILD_ID,),
            )
            await self.conn.commit()

    # ---------- Guild Settings & Channels ----------

    async def get_settings(self, guild_id: int) -> dict[str, Any]:
        async with self.conn.execute(
            "SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ) as cur:
            row = await cur.fetchone()
        if row:
            return dict(row)

        await self.conn.execute(
            "INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,)
        )
        await self.conn.commit()
        return await self.get_settings(guild_id)

    async def update_settings(self, guild_id: int, **kwargs: Any) -> dict[str, Any]:
        await self.get_settings(guild_id)
        allowed = {
            "levelup_channel_id",
            "weekly_channel_id",
            "last_weekly_post_key",
            "reward_mode",
            "channel_mode",
            "base_msg_xp",
            "xp_per_word",
            "max_word_bonus",
            "image_xp",
            "image_cooldown",
            "convo_bonus_xp",
            "msg_cooldown",
            "reaction_xp",
            "reaction_cooldown",
            "voice_xp_per_min",
            "voice_min_users",
        }
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if fields:
            clause = ", ".join(f"{k} = ?" for k in fields)
            values = list(fields.values()) + [guild_id]
            await self.conn.execute(
                f"UPDATE guild_settings SET {clause} WHERE guild_id = ?", values
            )
            await self.conn.commit()
        return await self.get_settings(guild_id)

    async def get_xp_channels(self, guild_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT channel_id FROM xp_channels WHERE guild_id = ?", (guild_id,)
        ) as cur:
            return [row["channel_id"] for row in await cur.fetchall()]

    async def add_xp_channel(self, guild_id: int, channel_id: int) -> None:
        await self.conn.execute(
            "INSERT OR IGNORE INTO xp_channels (guild_id, channel_id) VALUES (?, ?)",
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def remove_xp_channel(self, guild_id: int, channel_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM xp_channels WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    # ---------- Users & XP ----------

    async def get_user(self, guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM users WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def count_users_in_level_range(
        self, guild_id: int, min_level: int, max_level: Optional[int] = None
    ) -> int:
        """Counts members currently holding a rank tier (min_level <= level < max_level)."""
        if max_level is not None:
            async with self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE guild_id = ? AND level >= ? AND level < ?",
                (guild_id, min_level, max_level),
            ) as cur:
                return int((await cur.fetchone())["cnt"])
        async with self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM users WHERE guild_id = ? AND level >= ?",
            (guild_id, min_level),
        ) as cur:
            return int((await cur.fetchone())["cnt"])

    async def add_xp(
        self,
        guild_id: int,
        user_id: int,
        username: str,
        xp_delta: int,
        msg_delta: int = 0,
        voice_delta: int = 0,
        reaction_delta: int = 0,
        is_voice: bool = False,
        track_weekly: bool = True,
    ) -> tuple[int, int, int]:
        text_delta = 0 if is_voice else xp_delta
        existing = await self.get_user(guild_id, user_id)

        if existing:
            old_level = existing["level"]
            new_xp = max(0, existing["xp"] + xp_delta)
            new_text_xp = max(0, existing.get("text_xp", 0) + text_delta)
            new_level = level_from_xp(new_xp)
            await self.conn.execute(
                """
                UPDATE users
                SET username = ?, xp = ?, text_xp = ?, level = ?,
                    messages = messages + ?,
                    voice_minutes = voice_minutes + ?,
                    reactions = reactions + ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (
                    username,
                    new_xp,
                    new_text_xp,
                    new_level,
                    msg_delta,
                    voice_delta,
                    reaction_delta,
                    guild_id,
                    user_id,
                ),
            )
        else:
            old_level = 0
            new_xp = max(0, xp_delta)
            new_text_xp = max(0, text_delta)
            new_level = level_from_xp(new_xp)
            await self.conn.execute(
                """
                INSERT INTO users (
                    guild_id, user_id, username, xp, text_xp, level, messages, voice_minutes, reactions
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    user_id,
                    username,
                    new_xp,
                    new_text_xp,
                    new_level,
                    msg_delta,
                    voice_delta,
                    reaction_delta,
                ),
            )

        if track_weekly and (xp_delta > 0 or msg_delta > 0 or voice_delta > 0):
            wk = current_week_key()
            await self.conn.execute(
                """
                INSERT INTO weekly_stats (guild_id, user_id, week_key, xp, text_xp, voice_minutes, messages)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id, week_key) DO UPDATE SET
                    xp = weekly_stats.xp + excluded.xp,
                    text_xp = weekly_stats.text_xp + excluded.text_xp,
                    voice_minutes = weekly_stats.voice_minutes + excluded.voice_minutes,
                    messages = weekly_stats.messages + excluded.messages
                """,
                (guild_id, user_id, wk, max(0, xp_delta), max(0, text_delta), voice_delta, msg_delta),
            )

        await self.conn.commit()
        return old_level, new_level, new_xp

    async def set_xp(self, guild_id: int, user_id: int, username: str, xp: int) -> tuple[int, int]:
        xp = max(0, xp)
        new_level = level_from_xp(xp)
        existing = await self.get_user(guild_id, user_id)
        settings = await self.get_settings(guild_id)
        vmins = existing["voice_minutes"] if existing else 0
        new_text_xp = max(0, xp - vmins * settings["voice_xp_per_min"])

        await self.conn.execute(
            """
            INSERT INTO users (guild_id, user_id, username, xp, text_xp, level)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                username = excluded.username,
                xp = excluded.xp,
                text_xp = excluded.text_xp,
                level = excluded.level
            """,
            (guild_id, user_id, username, xp, new_text_xp, new_level),
        )
        await self.conn.commit()
        return new_level, xp

    async def get_rank(self, guild_id: int, user_id: int) -> int:
        async with self.conn.execute(
            """
            SELECT COUNT(*) + 1 AS rank
            FROM users
            WHERE guild_id = ?
              AND xp > COALESCE(
                  (SELECT xp FROM users WHERE guild_id = ? AND user_id = ?), -1
              )
            """,
            (guild_id, guild_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        return row["rank"] if row else 0

    async def get_all_users(self, guild_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM users WHERE guild_id = ? ORDER BY xp DESC", (guild_id,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_weekly_leaderboard(
        self, guild_id: int, week_key: Optional[str] = None
    ) -> list[dict[str, Any]]:
        wk = week_key or current_week_key()
        async with self.conn.execute(
            """
            SELECT
                u.user_id,
                u.username,
                u.xp,
                u.text_xp,
                u.level,
                u.messages,
                u.voice_minutes,
                u.reactions,
                w.xp AS weekly_xp,
                w.text_xp AS weekly_text_xp,
                w.voice_minutes AS weekly_voice_minutes,
                w.messages AS weekly_messages
            FROM weekly_stats w
            JOIN users u
              ON u.guild_id = w.guild_id AND u.user_id = w.user_id
            WHERE w.guild_id = ? AND w.week_key = ? AND w.xp > 0
            ORDER BY w.xp DESC, w.messages DESC
            """,
            (guild_id, wk),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def import_arcane_records(
        self, guild_id: int, records: list[dict[str, Any]]
    ) -> tuple[int, int, int]:
        imported = 0
        clamped = 0
        skipped = 0

        for entry in records:
            raw_id = entry.get("userId")
            if not raw_id:
                skipped += 1
                continue

            user_id = int(raw_id)
            username = str(entry.get("username") or "unknown")
            level = max(0, int(entry.get("level") or 0))
            raw_xp = max(0, int(entry.get("xp") or 0))
            messages = max(0, int(entry.get("messages") or 0))
            voice_minutes = max(0, int(entry.get("voice_minutes") or 0))
            reactions = max(0, int(entry.get("reactions") or 0))

            safe_xp = clamp_xp_for_level(level, raw_xp)
            if safe_xp != raw_xp:
                clamped += 1
            text_xp = max(0, int(entry.get("text_xp", safe_xp)))

            await self.conn.execute(
                """
                INSERT INTO users (
                    guild_id, user_id, username, xp, text_xp, level, messages, voice_minutes, reactions
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    username = excluded.username,
                    xp = excluded.xp,
                    text_xp = excluded.text_xp,
                    level = excluded.level,
                    messages = excluded.messages,
                    voice_minutes = MAX(users.voice_minutes, excluded.voice_minutes),
                    reactions = MAX(users.reactions, excluded.reactions)
                """,
                (
                    guild_id,
                    user_id,
                    username,
                    safe_xp,
                    text_xp,
                    level,
                    messages,
                    voice_minutes,
                    reactions,
                ),
            )
            imported += 1

        await self.conn.commit()
        return imported, clamped, skipped

    async def apply_vc_import(
        self,
        guild_id: int,
        entries: list[dict[str, Any]],
        xp_per_min: int = 3,
    ) -> tuple[int, int]:
        updated = 0
        total_xp_added = 0

        for entry in entries:
            user_id = int(entry["user_id"])
            username = str(entry.get("username") or "unknown")
            imported_mins = max(0, int(entry["voice_minutes"]))

            existing = await self.get_user(guild_id, user_id)
            if existing:
                old_mins = existing["voice_minutes"]
                delta_mins = max(0, imported_mins - old_mins)
                xp_gain = delta_mins * xp_per_min
                new_xp = existing["xp"] + xp_gain
                new_level = level_from_xp(new_xp)
                new_mins = max(old_mins, imported_mins)

                await self.conn.execute(
                    """
                    UPDATE users
                    SET username = ?, xp = ?, level = ?, voice_minutes = ?
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (username, new_xp, new_level, new_mins, guild_id, user_id),
                )
            else:
                xp_gain = imported_mins * xp_per_min
                new_xp = xp_gain
                new_level = level_from_xp(new_xp)

                await self.conn.execute(
                    """
                    INSERT INTO users (
                        guild_id, user_id, username, xp, text_xp, level, messages, voice_minutes, reactions
                    )
                    VALUES (?, ?, ?, ?, 0, ?, 0, ?, 0)
                    """,
                    (guild_id, user_id, username, new_xp, new_level, imported_mins),
                )

            updated += 1
            total_xp_added += xp_gain

        await self.conn.commit()
        return updated, total_xp_added

    # ---------- Role Rewards ----------

    async def set_role_reward(self, guild_id: int, level: int, role_id: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO role_rewards (guild_id, level, role_id)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, level) DO UPDATE SET role_id = excluded.role_id
            """,
            (guild_id, level, role_id),
        )
        await self.conn.commit()

    async def remove_role_reward(self, guild_id: int, level: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM role_rewards WHERE guild_id = ? AND level = ?",
            (guild_id, level),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def get_role_rewards(self, guild_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT level, role_id FROM role_rewards WHERE guild_id = ? ORDER BY level ASC",
            (guild_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # ---------- 2026 Wrapped Cache ----------

    async def save_wrapped_2026(self, guild_id: int, rows: list[dict[str, Any]]) -> None:
        await self.conn.execute("DELETE FROM wrapped_2026 WHERE guild_id = ?", (guild_id,))
        await self.conn.executemany(
            """
            INSERT INTO wrapped_2026 (
                guild_id, user_id, msg_count_2026, top_channel_id, top_channel_pct,
                top_word, top_word_count, top_emoji, top_emoji_count,
                top_reply_id, top_reply_count, peak_hour, busiest_day,
                busiest_day_count, longest_streak, images_sent, smashes_caught
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    guild_id,
                    r["user_id"],
                    r["msg_count_2026"],
                    r["top_channel_id"],
                    r["top_channel_pct"],
                    r["top_word"],
                    r["top_word_count"],
                    r["top_emoji"],
                    r["top_emoji_count"],
                    r["top_reply_id"],
                    r["top_reply_count"],
                    r["peak_hour"],
                    r["busiest_day"],
                    r["busiest_day_count"],
                    r["longest_streak"],
                    r["images_sent"],
                    r["smashes_caught"],
                )
                for r in rows
            ],
        )
        await self.conn.commit()

    async def get_wrapped_2026(self, guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM wrapped_2026 WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None
