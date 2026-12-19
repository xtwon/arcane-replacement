import asyncio
from datetime import datetime, timedelta, timezone
import io
import json
import os
import re
import time
from typing import Any, Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from leaderboard_card import build_leaderboard_image, build_levelup_image, build_rank_card

from leaderboard_card import (
    build_leaderboard_image,
    build_levelup_image,
    build_rank_card,
    build_wrapped_card,
)

from database import (
    EASTERN_TZ,
    Database,
    current_week_key,
    level_from_xp,
    previous_week_key,
    xp_for_level,
)
from leaderboard_card import build_leaderboard_image, build_levelup_image

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
DB_PATH = os.getenv("DB_PATH", "data/levels.db")

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
URL_RE = re.compile(r"https?://\S+")
MENTION_OR_EMOJI_RE = re.compile(r"<a?:\w+:\d+>|<[@#]&?!?\d+>")
WORD_RE = re.compile(r"\b[a-zA-Z0-9][a-zA-Z0-9']*[a-zA-Z0-9]\b")

USER_MENTION_RE = re.compile(r"<@!?(\d+)>")
DURATION_PART_RE = re.compile(
    r"(\d+(?:,\d+)*(?:\.\d+)?)\s*"
    r"(years?|yrs?|y|months?|mos?|weeks?|wks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
    re.IGNORECASE,
)
CLOCK_RE = re.compile(r"\b(\d+):(\d{2})(?::(\d{2}))?\b")
RANK_PREFIX_RE = re.compile(r"^\s*(?:[#*]?\d+[.):\s-]+|[🥇🥈🥉🏅🎖️]+\s*|\*\*#?\d+\*\*\.?\s*)")

# Exact Valorant rank milestones from your server's role list (level, name, RGB accent)
VALORANT_RANKS: list[tuple[int, str, tuple[int, int, int]]] = [
    (10, "Iron 3", (142, 148, 158)),
    (20, "Bronze 3", (176, 122, 78)),
    (30, "Silver 3", (196, 204, 212)),
    (40, "Gold 3", (236, 190, 64)),
    (50, "Platinum 3", (62, 186, 204)),
    (60, "Diamond 3", (184, 120, 245)),
    (80, "Ascendant 1", (46, 214, 132)),
    (100, "Ascendant 2", (46, 214, 132)),
    (120, "Ascendant 3", (46, 214, 132)),
    (140, "Immortal 1", (217, 56, 106)),
    (160, "Immortal 2", (217, 56, 106)),
    (180, "Immortal 3", (217, 56, 106)),
    (200, "Radiant", (255, 240, 168)),
    (250, "Radiant II", (255, 240, 168)),
    (300, "Radiant III", (255, 240, 168)),
]

LEADERBOARD_CATEGORIES = [
    ("overall", "Overall XP", "Combined text + voice XP rankings"),
    ("text", "Text Channel XP", "Text chat, images, and reactions only"),
    ("voice", "Voice Channel Time", "Total VC hours and milestone progress"),
    ("weekly", "Weekly Leaderboard", "Most XP earned this week (resets Fri 8:30 PM EST)"),
]
CATEGORY_LABELS = {k: lbl for k, lbl, _ in LEADERBOARD_CATEGORIES}


def get_newly_achieved_rank(
    old_level: int, new_level: int
) -> Optional[tuple[int, str, Optional[int], tuple[int, int, int]]]:
    """Returns (tier_level, rank_name, next_tier_level, color_rgb) if a rank threshold was crossed."""
    achieved = None
    for idx, (tier_lvl, name, color) in enumerate(VALORANT_RANKS):
        if old_level < tier_lvl <= new_level:
            next_lvl = VALORANT_RANKS[idx + 1][0] if idx + 1 < len(VALORANT_RANKS) else None
            achieved = (tier_lvl, name, next_lvl, color)
    return achieved

def get_current_rank(level: int) -> Optional[tuple[str, tuple[int, int, int]]]:
    """Returns (rank_name, color_rgb) for the member's highest unlocked Valorant rank."""
    current = None
    for tier_lvl, name, color in VALORANT_RANKS:
        if level >= tier_lvl:
            current = (name, color)
    return current

def extract_unique_words(text: str) -> list[str]:
    cleaned = URL_RE.sub(" ", text)
    cleaned = MENTION_OR_EMOJI_RE.sub(" ", cleaned)
    words = WORD_RE.findall(cleaned.lower())
    return list(dict.fromkeys(words))


def has_image_media(message: discord.Message) -> bool:
    for att in message.attachments:
        if att.content_type and att.content_type.startswith("image/"):
            return True
        if att.filename.lower().endswith(IMAGE_EXTS):
            return True
    for emb in message.embeds:
        if emb.type in ("image", "gifv") or emb.image.url:
            return True
    return False


def make_progress_bar(current: int, needed: int, length: int = 16) -> str:
    ratio = max(0.0, min(1.0, current / needed)) if needed > 0 else 1.0
    filled = round(ratio * length)
    return "█" * filled + "░" * (length - filled)


def parse_duration_minutes(text: str) -> Optional[int]:
    total_mins = 0.0
    matched = False

    for raw_val, unit in DURATION_PART_RE.findall(text):
        val = float(raw_val.replace(",", ""))
        u = unit.lower()
        if u.startswith("y"):
            total_mins += val * 525600
        elif u.startswith("mo"):
            total_mins += val * 43200
        elif u.startswith("w"):
            total_mins += val * 10080
        elif u.startswith("d"):
            total_mins += val * 1440
        elif u.startswith("h"):
            total_mins += val * 60
        elif u.startswith("m"):
            total_mins += val
        elif u.startswith("s"):
            total_mins += val / 60.0
        matched = True

    if matched:
        return round(total_mins)

    clock = CLOCK_RE.search(text)
    if clock:
        hrs = int(clock.group(1))
        mins = int(clock.group(2))
        secs = int(clock.group(3) or 0)
        return round(hrs * 60 + mins + secs / 60.0)

    return None


def extract_vc_rows(
    message: discord.Message,
    guild: discord.Guild,
    db_users: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    name_map: dict[str, tuple[int, str]] = {}
    for u in db_users:
        uname = str(u["username"]).lower().strip()
        if uname and uname != "unknown":
            name_map[uname] = (int(u["user_id"]), u["username"])
    for m in guild.members:
        name_map[m.name.lower()] = (m.id, m.name)
        name_map[m.display_name.lower()] = (m.id, m.name)
        if m.global_name:
            name_map[m.global_name.lower()] = (m.id, m.name)

    candidate_lines: list[str] = []
    if message.content:
        candidate_lines.extend(message.content.splitlines())
    for emb in message.embeds:
        if emb.description:
            candidate_lines.extend(emb.description.splitlines())
        for field in emb.fields:
            val_lines = [ln.strip() for ln in field.value.splitlines() if ln.strip()]
            if len(val_lines) == 1 and parse_duration_minutes(val_lines[0]) is not None:
                candidate_lines.append(f"{field.name} — {val_lines[0]}")
            else:
                candidate_lines.extend(val_lines)

    found: list[dict[str, Any]] = []
    unmatched: list[str] = []

    for raw_line in candidate_lines:
        line = raw_line.replace("`", "").strip()
        if not line:
            continue

        mention = USER_MENTION_RE.search(line)
        if mention:
            uid = int(mention.group(1))
            after = line[mention.end():]
            mins = parse_duration_minutes(after)
            if mins is not None:
                member = guild.get_member(uid)
                uname = member.name if member else str(uid)
                found.append({"user_id": uid, "username": uname, "voice_minutes": mins})
            continue

        cleaned = RANK_PREFIX_RE.sub("", line).strip()
        parts = re.split(r"\s*(?:—|–|•|\||:|\s-\s)\s*", cleaned, maxsplit=1)
        if len(parts) == 2:
            raw_name = parts[0].strip("*_@ ")
            mins = parse_duration_minutes(parts[1])
            if mins is not None and raw_name:
                hit = name_map.get(raw_name.lower())
                if hit:
                    found.append({"user_id": hit[0], "username": hit[1], "voice_minutes": mins})
                else:
                    unmatched.append(f"{raw_name} ({mins / 60:.1f}h)")

    return found, unmatched


class LeaderboardSelect(discord.ui.Select):
    def __init__(self, current_category: str):
        options = [
            discord.SelectOption(
                label=label,
                value=key,
                description=desc,
                default=(key == current_category),
            )
            for key, label, desc in LEADERBOARD_CATEGORIES
        ]
        super().__init__(placeholder="Select leaderboard view...", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: LeaderboardView = self.view
        view.category = self.values[0]
        view.page = 1
        await interaction.response.defer()
        file = await view.render_file()
        await interaction.edit_original_response(attachments=[file], view=view)


class LeaderboardView(discord.ui.View):
    def __init__(
        self,
        bot_ref: "LevelBot",
        guild: discord.Guild,
        category: str = "overall",
        page: int = 1,
    ):
        super().__init__(timeout=180)
        self.bot = bot_ref
        self.guild = guild
        self.category = category
        self.page = max(1, page)
        self.total_pages = 1

        self.selector = LeaderboardSelect(self.category)
        self.add_item(self.selector)

    def _sync_controls(self) -> None:
        for opt in self.selector.options:
            opt.default = opt.value == self.category
        self.prev_btn.disabled = self.page <= 1
        self.next_btn.disabled = self.page >= self.total_pages
        self.page_btn.label = f"Page {self.page} / {self.total_pages}"

    async def render_file(self) -> discord.File:
        if self.category == "weekly":
            users = await self.bot.db.get_weekly_leaderboard(self.guild.id)
        else:
            users = await self.bot.db.get_all_users(self.guild.id)
            if self.category == "text":
                users = [u for u in users if u.get("text_xp", 0) > 0]
                users.sort(key=lambda r: (r.get("text_xp", 0), r["messages"]), reverse=True)
            elif self.category == "voice":
                users = [u for u in users if r_vc(u) > 0]
                users.sort(key=lambda r: (r["voice_minutes"], r["xp"]), reverse=True)
            else:
                users.sort(key=lambda r: (r["xp"], r["messages"]), reverse=True)

        per_page = 10
        total = len(users)
        self.total_pages = max(1, (total + per_page - 1) // per_page)
        self.page = max(1, min(self.page, self.total_pages))

        start = (self.page - 1) * per_page
        page_rows = users[start : start + per_page]
        top_weekly_xp = users[0].get("weekly_xp", 1) if (self.category == "weekly" and users) else 1

        enriched: list[dict[str, Any]] = []
        avatar_urls: list[str] = []

        for idx, row in enumerate(page_rows, start=start + 1):
            uid = int(row["user_id"])
            member = self.guild.get_member(uid)
            uname = member.name if member else row["username"]
            if member:
                av_url = member.display_avatar.replace(format="png", size=128).url
            else:
                av_url = f"https://cdn.discordapp.com/embed/avatars/{(uid >> 22) % 6}.png"

            item = dict(row)
            item["rank"] = idx
            item["username"] = uname
            item["text_xp"] = item.get("text_xp", 0)
            enriched.append(item)
            avatar_urls.append(av_url)

        self._sync_controls()

        png_bytes = await build_leaderboard_image(
            guild_name=self.guild.name,
            category=self.category,
            category_label=CATEGORY_LABELS.get(self.category, "Overall XP"),
            page=self.page,
            total_pages=self.total_pages,
            rows=enriched,
            avatar_urls=avatar_urls,
            top_weekly_xp=top_weekly_xp,
        )
        return discord.File(io.BytesIO(png_bytes), filename="leaderboard.png")

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary, row=1)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(1, self.page - 1)
        await interaction.response.defer()
        file = await self.render_file()
        await interaction.edit_original_response(attachments=[file], view=self)

    @discord.ui.button(label="Page 1 / 1", style=discord.ButtonStyle.secondary, disabled=True, row=1)
    async def page_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        pass

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary, row=1)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = min(self.total_pages, self.page + 1)
        await interaction.response.defer()
        file = await self.render_file()
        await interaction.edit_original_response(attachments=[file], view=self)


def r_vc(row: dict[str, Any]) -> int:
    return int(row.get("voice_minutes") or 0)


class LevelBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

        self.db = Database(DB_PATH)
        self.msg_cooldowns: dict[tuple[int, int], float] = {}
        self.img_cooldowns: dict[tuple[int, int], float] = {}
        self.react_cooldowns: dict[tuple[int, int], float] = {}
        self.last_speaker: dict[int, tuple[int, float]] = {}
        self.vc_captures: dict[int, dict[str, Any]] = {}
        self.recent_msgs: dict[tuple[int, int], list[str]] = {}
        self.last_msg_ts: dict[tuple[int, int], datetime] = {}

    async def setup_hook(self) -> None:
        await self.db.connect()
        self.voice_xp_loop.start()
        self.weekly_highlights_loop.start()

        if GUILD_ID:
            guild_obj = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild_obj)
            await self.tree.sync(guild=guild_obj)
            print(f"Synced slash commands to test guild {GUILD_ID}.")
        else:
            await self.tree.sync()
            print("Synced global slash commands.")

    async def close(self) -> None:
        self.voice_xp_loop.cancel()
        self.weekly_highlights_loop.cancel()
        await self.db.close()
        await super().close()

    async def on_ready(self) -> None:
        print(f"Logged in as {self.user} (ID: {self.user.id})")

    # ---------- VCStats Live Embed Capture ----------

    async def _capture_vc_message(self, message: discord.Message) -> None:
        if not message.guild or message.channel.id not in self.vc_captures:
            return
        if not message.author.bot or (self.user and message.author.id == self.user.id):
            return

        session = self.vc_captures[message.channel.id]
        db_users = await self.db.get_all_users(message.guild.id)
        rows, unmatched = extract_vc_rows(message, message.guild, db_users)

        if not rows and not unmatched:
            print(f"[VC CAPTURE] Saw bot message from {message.author} but parsed 0 rows.")
            for emb in message.embeds:
                print("  DESC:", repr(emb.description))
                print("  FIELDS:", [(f.name, f.value) for f in emb.fields])
            return

        for r in rows:
            uid = r["user_id"]
            prev = session["entries"].get(uid)
            if not prev or r["voice_minutes"] > prev["voice_minutes"]:
                session["entries"][uid] = r
        for u in unmatched:
            session["unmatched"].add(u)

        print(
            f"[VC CAPTURE] Parsed {len(rows)} rows from {message.author.name} "
            f"(total unique: {len(session['entries'])}, unmatched: {len(session['unmatched'])})"
        )

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        await self._capture_vc_message(after)

    # ---------- Channel Filter ----------

    async def is_xp_channel(
        self, guild_id: int, channel: Optional[discord.abc.GuildChannel | discord.Thread]
    ) -> bool:
        if channel is None:
            return False
        settings = await self.db.get_settings(guild_id)
        mode = settings["channel_mode"]
        if mode == "all":
            return True

        listed = set(await self.db.get_xp_channels(guild_id))
        parent_id = getattr(channel, "parent_id", None)
        is_listed = (channel.id in listed) or (parent_id in listed)

        if mode == "allowlist":
            return is_listed
        if mode == "blocklist":
            return not is_listed
        return True

    # ---------- Role Reward Sync & Level-Up Cards ----------

    async def sync_member_roles(self, member: discord.Member, level: int) -> list[discord.Role]:
        rewards = await self.db.get_role_rewards(member.guild.id)
        if not rewards:
            return []

        me = member.guild.me
        if not me or not me.guild_permissions.manage_roles:
            return []

        settings = await self.db.get_settings(member.guild.id)
        mode = settings["reward_mode"]

        eligible = [r for r in rewards if r["level"] <= level]
        if mode == "replace" and eligible:
            target_ids = {eligible[-1]["role_id"]}
        else:
            target_ids = {r["role_id"] for r in eligible}

        all_reward_ids = {r["role_id"] for r in rewards}
        to_add: list[discord.Role] = []
        to_remove: list[discord.Role] = []

        for rid in all_reward_ids:
            role = member.guild.get_role(rid)
            if not role or role >= me.top_role or role.managed:
                continue
            has_role = role in member.roles
            if rid in target_ids and not has_role:
                to_add.append(role)
            elif rid not in target_ids and has_role:
                to_remove.append(role)

        if to_add:
            await member.add_roles(*to_add, reason=f"Reached level {level}")
        if to_remove:
            await member.remove_roles(*to_remove, reason=f"Level role sync (level {level})")

        return to_add

    async def build_levelup_payload(
            self,
            member: discord.Member,
            old_level: int,
            new_level: int,
        ) -> tuple[str, discord.File]:
            rank_hit = get_newly_achieved_rank(old_level, new_level)
            avatar_url = member.display_avatar.replace(format="png", size=256).url

            if rank_hit:
                tier_lvl, rank_name, next_tier_lvl, rank_color = rank_hit

                rewards = await self.db.get_role_rewards(member.guild.id)
                reward_role_id = next(
                    (r["role_id"] for r in rewards if r["level"] == tier_lvl), None
                )
                role = member.guild.get_role(reward_role_id) if reward_role_id else None

                if role is not None:
                    holder_ids = {m.id for m in role.members if not m.bot}
                    holder_ids.add(member.id)
                    count = len(holder_ids)
                else:
                    settings = await self.db.get_settings(member.guild.id)
                    upper = None if settings["reward_mode"] == "stack" else next_tier_lvl
                    count = await self.db.count_users_in_level_range(
                        member.guild.id, tier_lvl, upper
                    )
                    count = max(1, count)

                noun = "person who is" if count == 1 else "people who are"
                verb = "is" if count == 1 else "are"
                content = (
                    f"{member.mention} has reached Level {new_level}! and achieved **{rank_name}**! "
                    f"Congratulations! There {verb} now **{count}** {noun} **{rank_name}**."
                )
                png_bytes = await build_levelup_image(
                    avatar_url, old_level, new_level, rank_name=rank_name, rank_color=rank_color
                )
            else:
                content = f"{member.mention} has reached Level {new_level}!"
                png_bytes = await build_levelup_image(avatar_url, old_level, new_level)

            return content, discord.File(io.BytesIO(png_bytes), filename="levelup.png")

    async def announce_level_up(
        self,
        member: discord.Member,
        old_level: int,
        new_level: int,
        fallback_channel: Optional[discord.abc.Messageable] = None,
    ) -> None:
        settings = await self.db.get_settings(member.guild.id)
        channel = None
        if settings["levelup_channel_id"]:
            channel = member.guild.get_channel(settings["levelup_channel_id"])
        if channel is None:
            channel = fallback_channel
        if channel is None:
            return

        content, card_file = await self.build_levelup_payload(member, old_level, new_level)
        try:
            await channel.send(content=content, file=card_file)
        except discord.Forbidden:
            pass

    # ---------- Weekly Highlights Builder & Friday 8:30 PM EST Scheduler ----------

    async def build_weekly_highlights_payload(
        self, guild: discord.Guild, week_key: str
    ) -> Optional[tuple[str, discord.File]]:
        users = await self.db.get_weekly_leaderboard(guild.id, week_key=week_key)
        if not users:
            return None

        top_rows = users[:10]
        top_weekly_xp = top_rows[0].get("weekly_xp", 1)

        enriched: list[dict[str, Any]] = []
        avatar_urls: list[str] = []

        for idx, row in enumerate(top_rows, start=1):
            uid = int(row["user_id"])
            member = guild.get_member(uid)
            uname = member.name if member else row["username"]
            if member:
                av_url = member.display_avatar.replace(format="png", size=128).url
            else:
                av_url = f"https://cdn.discordapp.com/embed/avatars/{(uid >> 22) % 6}.png"

            item = dict(row)
            item["rank"] = idx
            item["username"] = uname
            item["text_xp"] = item.get("text_xp", 0)
            enriched.append(item)
            avatar_urls.append(av_url)

        png_bytes = await build_leaderboard_image(
            guild_name=guild.name,
            category="weekly",
            category_label="Weekly XP Highlights",
            page=1,
            total_pages=1,
            rows=enriched,
            avatar_urls=avatar_urls,
            top_weekly_xp=top_weekly_xp,
        )

        winner_id = top_rows[0]["user_id"]
        winner_xp = top_rows[0]["weekly_xp"]
        header = (
            f"🏆 **Weekly XP Highlights**\n"
            f"This week's #1 most active member is <@{winner_id}> with **+{winner_xp:,} XP**! "
            f"Weekly XP has now reset for the new week."
        )
        return header, discord.File(io.BytesIO(png_bytes), filename="weekly_highlights.png")

    @tasks.loop(minutes=1)
    async def weekly_highlights_loop(self) -> None:
        now_et = datetime.now(EASTERN_TZ)
        # Friday (4) between 8:30 PM and 8:59 PM Eastern Time
        if now_et.weekday() != 4 or now_et.hour != 20 or now_et.minute < 30:
            return

        finished_week = previous_week_key(now_et)
        for guild in self.guilds:
            settings = await self.db.get_settings(guild.id)
            if settings.get("last_weekly_post_key") == finished_week:
                continue

            target_cid = settings.get("weekly_channel_id") or settings.get("levelup_channel_id")
            channel = guild.get_channel(target_cid) if target_cid else None
            if not channel:
                continue

            payload = await self.build_weekly_highlights_payload(guild, finished_week)
            await self.db.update_settings(guild.id, last_weekly_post_key=finished_week)
            if not payload:
                continue

            content, file = payload
            try:
                await channel.send(content=content, file=file)
                print(f"[WEEKLY] Posted Friday 8:30 PM highlights for {guild.name} ({finished_week}).")
            except discord.Forbidden:
                print(f"[WEEKLY] Missing permission to post in #{channel.name}.")

    @weekly_highlights_loop.before_loop
    async def before_weekly_loop(self) -> None:
        await self.wait_until_ready()

# ---------- Intricate Message + Image XP Listener ----------

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            await self._capture_vc_message(message)
            return

        if not message.guild:
            return

        if not await self.is_xp_channel(message.guild.id, message.channel):
            return

        settings = await self.db.get_settings(message.guild.id)
        key = (message.guild.id, message.author.id)
        now = time.monotonic()

        words = extract_unique_words(message.content)
        has_img = has_image_media(message)

        prev = self.last_speaker.get(message.channel.id)
        is_reply_to_other = False
        if message.reference and message.reference.resolved:
            ref_msg = message.reference.resolved
            if isinstance(ref_msg, discord.Message) and ref_msg.author.id != message.author.id:
                is_reply_to_other = True
        is_recent_exchange = bool(prev and prev[0] != message.author.id and (now - prev[1]) <= 120)
        is_active_convo = is_reply_to_other or is_recent_exchange

        self.last_speaker[message.channel.id] = (message.author.id, now)

        base_xp = 0
        word_xp = 0
        convo_xp = 0
        img_xp = 0

        msg_ready = (now - self.msg_cooldowns.get(key, 0.0)) >= settings["msg_cooldown"]
        img_ready = (now - self.img_cooldowns.get(key, 0.0)) >= settings["image_cooldown"]

        if msg_ready and words:
            base_xp = settings["base_msg_xp"]
            extra_words = min(max(0, len(words) - 1), settings["max_word_bonus"])
            word_xp = extra_words * settings["xp_per_word"]
            if is_active_convo and len(words) >= 2:
                convo_xp = settings["convo_bonus_xp"]
            self.msg_cooldowns[key] = now

        if has_img and img_ready:
            img_xp = settings["image_xp"]
            self.img_cooldowns[key] = now

        msg_dt = message.created_at
        prev_ts = self.last_msg_ts.get(key)
        gap_sec = (msg_dt - prev_ts).total_seconds() if prev_ts else None
        recent = self.recent_msgs.setdefault(key, [])

        exploit_score, exploit_reasons = analyze_message_for_exploit(
            content=message.content,
            words=words,
            has_img=has_img,
            recent_contents=recent,
            gap_from_prev_sec=gap_sec,
            msg_cooldown=settings["msg_cooldown"],
        )

        self.last_msg_ts[key] = msg_dt
        norm_msg = " ".join(message.content.lower().split())
        if norm_msg:
            recent.append(norm_msg)
            if len(recent) > 15:
                recent.pop(0)

        total_gain = base_xp + word_xp + convo_xp + img_xp

        if exploit_score >= 3 and total_gain > 0:
            ch_name = getattr(message.channel, "name", str(message.channel.id))
            print(
                f"[ANTI-EXPLOIT] Blocked +{total_gain} XP for {message.author.name} "
                f"in #{ch_name} (score={exploit_score}: {', '.join(exploit_reasons)})"
            )
            total_gain = 0

        old_lvl, new_lvl, _ = await self.db.add_xp(
            message.guild.id,
            message.author.id,
            message.author.name,
            xp_delta=total_gain,
            msg_delta=1,
            is_voice=False,
        )

        if total_gain > 0:
            ch_name = getattr(message.channel, "name", str(message.channel.id))
            print(
                f"[XP] {message.author.name} in #{ch_name}: +{total_gain} XP "
                f"(base={base_xp}, words={word_xp} [{len(words)}u], convo={convo_xp}, img={img_xp})"
            )

        if new_lvl > old_lvl and isinstance(message.author, discord.Member):
            await self.sync_member_roles(message.author, new_lvl)
            await self.announce_level_up(
                message.author, old_lvl, new_lvl, fallback_channel=message.channel
            )

    # ---------- Reaction XP Listener ----------

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if not payload.guild_id or (self.user and payload.user_id == self.user.id):
            return

        guild = self.get_guild(payload.guild_id)
        if not guild:
            return

        member = payload.member or guild.get_member(payload.user_id)
        if not member or member.bot:
            return

        channel = guild.get_channel_or_thread(payload.channel_id)
        if not await self.is_xp_channel(guild.id, channel):
            return

        msg_author_id = getattr(payload, "message_author_id", None)
        if msg_author_id is None:
            cached = discord.utils.get(self.cached_messages, id=payload.message_id)
            if cached:
                msg_author_id = cached.author.id
        if msg_author_id == member.id:
            return

        settings = await self.db.get_settings(guild.id)
        if settings["reaction_xp"] <= 0:
            return

        key = (guild.id, member.id)
        now = time.monotonic()
        if (now - self.react_cooldowns.get(key, 0.0)) < settings["reaction_cooldown"]:
            return

        self.react_cooldowns[key] = now
        gain = settings["reaction_xp"]

        old_lvl, new_lvl, _ = await self.db.add_xp(
            guild.id,
            member.id,
            member.name,
            xp_delta=gain,
            reaction_delta=1,
            is_voice=False,
        )

        ch_name = getattr(channel, "name", str(payload.channel_id))
        print(f"[XP] {member.name} reacted in #{ch_name}: +{gain} XP")

        if new_lvl > old_lvl:
            await self.sync_member_roles(member, new_lvl)
            fallback = channel if isinstance(channel, discord.abc.Messageable) else None
            await self.announce_level_up(member, old_lvl, new_lvl, fallback_channel=fallback)

    # ---------- Voice XP Loop ----------

    @tasks.loop(minutes=1)
    async def voice_xp_loop(self) -> None:
        for guild in self.guilds:
            settings = await self.db.get_settings(guild.id)
            rate = settings["voice_xp_per_min"]
            min_users = settings["voice_min_users"]
            if rate <= 0:
                continue

            for vc in guild.voice_channels:
                if guild.afk_channel and vc.id == guild.afk_channel.id:
                    continue

                active_members = [
                    m
                    for m in vc.members
                    if not m.bot
                    and m.voice
                    and not m.voice.self_mute
                    and not m.voice.self_deaf
                    and not m.voice.mute
                    and not m.voice.deaf
                ]

                if len(active_members) < min_users:
                    continue

                for member in active_members:
                    old_lvl, new_lvl, _ = await self.db.add_xp(
                        guild.id,
                        member.id,
                        member.name,
                        xp_delta=rate,
                        voice_delta=1,
                        is_voice=True,
                    )
                    if new_lvl > old_lvl:
                        await self.sync_member_roles(member, new_lvl)
                        await self.announce_level_up(member, old_lvl, new_lvl)

    @voice_xp_loop.before_loop
    async def before_voice_loop(self) -> None:
        await self.wait_until_ready()


bot = LevelBot()


# ==================== USER COMMANDS ====================


@bot.tree.command(name="rank", description="Check your (or another member's) level and XP")
@app_commands.describe(member="Leave blank to view your own rank")
async def rank_cmd(
    interaction: discord.Interaction, member: Optional[discord.Member] = None
) -> None:
    target = member or interaction.user
    data = await bot.db.get_user(interaction.guild_id, target.id)
    if not data:
        await interaction.response.send_message(
            f"{target.display_name} hasn't earned any XP yet.", ephemeral=True
        )
        return

    await interaction.response.defer()

    level = data["level"]
    total_xp = data["xp"]
    txt_xp = data.get("text_xp", 0)
    txt_lvl = level_from_xp(txt_xp)
    cur_floor = xp_for_level(level)
    next_floor = xp_for_level(level + 1)
    in_level_xp = max(0, total_xp - cur_floor)
    needed_xp = max(1, next_floor - cur_floor)
    rank_pos = await bot.db.get_rank(interaction.guild_id, target.id)

    cur_rank = get_current_rank(level)
    rank_name = cur_rank[0] if cur_rank else None
    rank_color = cur_rank[1] if cur_rank else None
    avatar_url = target.display_avatar.replace(format="png", size=256).url

    png_bytes = await build_rank_card(
        avatar_url=avatar_url,
        display_name=target.display_name,
        username=target.name,
        rank_pos=rank_pos,
        level=level,
        total_xp=total_xp,
        txt_level=txt_lvl,
        txt_xp=txt_xp,
        voice_minutes=data["voice_minutes"],
        messages=data["messages"],
        reactions=data.get("reactions", 0),
        in_level_xp=in_level_xp,
        needed_xp=needed_xp,
        rank_name=rank_name,
        rank_color=rank_color,
    )
    await interaction.followup.send(file=discord.File(io.BytesIO(png_bytes), filename="rank.png"))


@bot.tree.command(name="leaderboard", description="View the server XP leaderboard")
@app_commands.describe(
    category="Choose which leaderboard to open first",
    page="Starting page number (10 members per page)",
)
async def leaderboard_cmd(
    interaction: discord.Interaction,
    category: Literal["overall", "text", "voice", "weekly"] = "overall",
    page: int = 1,
) -> None:
    await interaction.response.defer()
    view = LeaderboardView(bot, interaction.guild, category=category, page=page)
    file = await view.render_file()
    await interaction.followup.send(file=file, view=view)


# ==================== PREVIEW / TEST COMMANDS ====================


@bot.tree.command(name="test_levelup", description="Preview the level-up or Valorant rank-up card")
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(
    new_level="Level to preview (e.g., 26 for normal, 140 for Immortal 1)",
    member="Member to show on the card (defaults to you)",
)
async def test_levelup_cmd(
    interaction: discord.Interaction,
    new_level: app_commands.Range[int, 1, 500] = 26,
    member: Optional[discord.Member] = None,
) -> None:
    await interaction.response.defer()
    target = member or interaction.user
    content, card_file = await bot.build_levelup_payload(target, new_level - 1, new_level)
    await interaction.followup.send(content=content, file=card_file)


@bot.tree.command(name="weekly_highlights", description="Post the Weekly XP Highlights card right now")
@app_commands.default_permissions(manage_guild=True)
async def weekly_highlights_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    wk = current_week_key()
    payload = await bot.build_weekly_highlights_payload(interaction.guild, wk)
    if not payload:
        await interaction.followup.send("No weekly XP recorded yet for this week.", ephemeral=True)
        return
    content, card_file = payload
    content = content.replace(" Weekly XP has now reset for the new week.", "")
    await interaction.followup.send(content=content, file=card_file)


# ==================== CHANNEL & XP RULE COMMANDS ====================

channels_group = app_commands.Group(
    name="channels",
    description="Manage which channels earn XP",
    default_permissions=discord.Permissions(manage_guild=True),
)


@channels_group.command(name="list", description="View XP channel mode and listed channels")
async def channels_list(interaction: discord.Interaction) -> None:
    s = await bot.db.get_settings(interaction.guild_id)
    cids = await bot.db.get_xp_channels(interaction.guild_id)
    ch_text = "\n".join(f"• <#{cid}> (`{cid}`)" for cid in cids) or "*None listed*"
    await interaction.response.send_message(
        f"**Channel Mode:** `{s['channel_mode']}`\n{ch_text}", ephemeral=True
    )


@channels_group.command(name="add", description="Add a channel to the XP channel list")
async def channels_add(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    await bot.db.add_xp_channel(interaction.guild_id, channel.id)
    await interaction.response.send_message(f"Added {channel.mention} to the XP channel list.", ephemeral=True)


@channels_group.command(name="remove", description="Remove a channel from the XP channel list")
async def channels_remove(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    removed = await bot.db.remove_xp_channel(interaction.guild_id, channel.id)
    msg = f"Removed {channel.mention}." if removed else f"{channel.mention} wasn't in the list."
    await interaction.response.send_message(msg, ephemeral=True)


@channels_group.command(name="mode", description="Switch between allowlist, blocklist, or all channels")
async def channels_mode(
    interaction: discord.Interaction, mode: Literal["allowlist", "blocklist", "all"]
) -> None:
    await bot.db.update_settings(interaction.guild_id, channel_mode=mode)
    await interaction.response.send_message(f"XP channel mode set to **`{mode}`**.", ephemeral=True)


bot.tree.add_command(channels_group)


@bot.tree.command(name="xp_rules", description="View or tune word, image, conversation, and reaction XP")
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(
    base_msg_xp="Base XP for sending a valid message (default 10)",
    xp_per_word="XP per additional unique word (default 4)",
    max_word_bonus="Max additional unique words counted per message (default 25)",
    convo_bonus_xp="Bonus XP for replying/conversing with another member (default 10)",
    image_xp="Bonus XP for posting an image/GIF (default 20)",
    image_cooldown="Seconds between image XP bonuses (default 60)",
    msg_cooldown="Seconds between message XP gains (default 20)",
    reaction_xp="XP for reacting to another member's message (default 25)",
    reaction_cooldown="Seconds between reaction XP gains (default 300 = 5 min)",
)
async def xp_rules_cmd(
    interaction: discord.Interaction,
    base_msg_xp: Optional[app_commands.Range[int, 0, 200]] = None,
    xp_per_word: Optional[app_commands.Range[int, 0, 50]] = None,
    max_word_bonus: Optional[app_commands.Range[int, 0, 100]] = None,
    convo_bonus_xp: Optional[app_commands.Range[int, 0, 200]] = None,
    image_xp: Optional[app_commands.Range[int, 0, 200]] = None,
    image_cooldown: Optional[app_commands.Range[int, 5, 3600]] = None,
    msg_cooldown: Optional[app_commands.Range[int, 0, 600]] = None,
    reaction_xp: Optional[app_commands.Range[int, 0, 200]] = None,
    reaction_cooldown: Optional[app_commands.Range[int, 5, 3600]] = None,
) -> None:
    updates = {
        k: v
        for k, v in {
            "base_msg_xp": base_msg_xp,
            "xp_per_word": xp_per_word,
            "max_word_bonus": max_word_bonus,
            "convo_bonus_xp": convo_bonus_xp,
            "image_xp": image_xp,
            "image_cooldown": image_cooldown,
            "msg_cooldown": msg_cooldown,
            "reaction_xp": reaction_xp,
            "reaction_cooldown": reaction_cooldown,
        }.items()
        if v is not None
    }
    s = await bot.db.update_settings(interaction.guild_id, **updates)
    cids = await bot.db.get_xp_channels(interaction.guild_id)
    ch_summary = ", ".join(f"<#{cid}>" for cid in cids) or "None"

    await interaction.response.send_message(
        f"**Active XP Rules**\n"
        f"• Base message XP: `{s['base_msg_xp']}` (`{s['msg_cooldown']}s` cooldown)\n"
        f"• Additional unique words: `+{s['xp_per_word']} XP/word` (cap: `{s['max_word_bonus']}` extra words)\n"
        f"• Active conversation bonus: `+{s['convo_bonus_xp']} XP`\n"
        f"• Image/GIF bonus: `+{s['image_xp']} XP` (`{s['image_cooldown']}s` cooldown)\n"
        f"• Reaction XP: `+{s['reaction_xp']} XP` (`{s['reaction_cooldown']}s` cooldown)\n"
        f"• Channels (`{s['channel_mode']}`): {ch_summary}",
        ephemeral=True,
    )


# ==================== REWARD COMMANDS ====================

reward_group = app_commands.Group(
    name="reward",
    description="Manage level role rewards",
    default_permissions=discord.Permissions(manage_guild=True),
)


@reward_group.command(name="add", description="Assign a role reward to a level")
async def reward_add(
    interaction: discord.Interaction, level: app_commands.Range[int, 1, 500], role: discord.Role
) -> None:
    if role >= interaction.guild.me.top_role:
        await interaction.response.send_message(
            f"Move my bot role **above** {role.mention} in Server Settings → Roles first.",
            ephemeral=True,
        )
        return
    await bot.db.set_role_reward(interaction.guild_id, level, role.id)
    await interaction.response.send_message(
        f"Saved reward: **Level {level}** → {role.mention}.", ephemeral=True
    )


@reward_group.command(name="remove", description="Remove the role reward for a level")
async def reward_remove(interaction: discord.Interaction, level: int) -> None:
    removed = await bot.db.remove_role_reward(interaction.guild_id, level)
    msg = f"Removed reward for **Level {level}**." if removed else f"No reward set for Level {level}."
    await interaction.response.send_message(msg, ephemeral=True)


@reward_group.command(name="list", description="List all configured level role rewards")
async def reward_list(interaction: discord.Interaction) -> None:
    rewards = await bot.db.get_role_rewards(interaction.guild_id)
    settings = await bot.db.get_settings(interaction.guild_id)
    if not rewards:
        await interaction.response.send_message("No level role rewards configured yet.", ephemeral=True)
        return

    lines = [f"• **Level {r['level']}** → <@&{r['role_id']}>" for r in rewards]
    embed = discord.Embed(
        title=f"Role Rewards (Mode: {settings['reward_mode']})",
        description="\n".join(lines),
        color=0x2FC4B2,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@reward_group.command(name="mode", description="Choose whether level roles stack or replace older ones")
async def reward_mode(
    interaction: discord.Interaction, mode: Literal["stack", "replace"]
) -> None:
    await bot.db.update_settings(interaction.guild_id, reward_mode=mode)
    await interaction.response.send_message(
        f"Role reward mode set to **`{mode}`**. Run `/reward sync` to update existing members.",
        ephemeral=True,
    )


@reward_group.command(name="sync", description="Sync earned level roles for all members currently in the server")
async def reward_sync(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    users = await bot.db.get_all_users(interaction.guild_id)
    updated = 0

    for row in users:
        member = interaction.guild.get_member(row["user_id"])
        if not member or member.bot:
            continue
        try:
            added = await bot.sync_member_roles(member, row["level"])
            if added:
                updated += 1
            await asyncio.sleep(0.25)
        except discord.HTTPException:
            continue

    await interaction.followup.send(
        f"Role sync complete. Updated roles for **{updated}** server members.", ephemeral=True
    )


bot.tree.add_command(reward_group)


# ==================== ADMIN / DATA COMMANDS ====================

xp_group = app_commands.Group(
    name="xp",
    description="Manually adjust member XP",
    default_permissions=discord.Permissions(manage_guild=True),
)


@xp_group.command(name="set", description="Set a member's exact total XP")
async def xp_set(interaction: discord.Interaction, member: discord.Member, xp: int) -> None:
    new_lvl, final_xp = await bot.db.set_xp(interaction.guild_id, member.id, member.name, xp)
    await bot.sync_member_roles(member, new_lvl)
    await interaction.response.send_message(
        f"Set {member.mention} to **{final_xp:,} XP** (Level {new_lvl}).", ephemeral=True
    )


@xp_group.command(name="add", description="Add (or subtract) XP from a member")
async def xp_add(interaction: discord.Interaction, member: discord.Member, amount: int) -> None:
    old_lvl, new_lvl, final_xp = await bot.db.add_xp(
        interaction.guild_id, member.id, member.name, xp_delta=amount, track_weekly=False
    )
    await bot.sync_member_roles(member, new_lvl)
    if new_lvl > old_lvl:
        await bot.announce_level_up(
            member, old_lvl, new_lvl, fallback_channel=interaction.channel
        )
    await interaction.response.send_message(
        f"Updated {member.mention} by {amount:+,} XP → **{final_xp:,} XP** (Level {new_lvl}).",
        ephemeral=True,
    )


bot.tree.add_command(xp_group)


@bot.tree.command(name="config", description="Configure level-up channel, Friday weekly channel, and Voice XP")
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(
    levelup_channel="Channel for level-up cards (leave blank to keep current)",
    weekly_channel="Channel for Friday 8:30 PM EST Weekly XP Highlights",
    voice_xp_per_min="XP awarded per active voice minute (0 disables Voice XP)",
    voice_min_users="Minimum unmuted humans required in a voice channel (anti-AFK)",
)
async def config_cmd(
    interaction: discord.Interaction,
    levelup_channel: Optional[discord.TextChannel] = None,
    weekly_channel: Optional[discord.TextChannel] = None,
    voice_xp_per_min: Optional[app_commands.Range[int, 0, 500]] = None,
    voice_min_users: Optional[app_commands.Range[int, 1, 20]] = None,
) -> None:
    updates = {}
    if levelup_channel is not None:
        updates["levelup_channel_id"] = levelup_channel.id
    if weekly_channel is not None:
        updates["weekly_channel_id"] = weekly_channel.id
    if voice_xp_per_min is not None:
        updates["voice_xp_per_min"] = voice_xp_per_min
    if voice_min_users is not None:
        updates["voice_min_users"] = voice_min_users

    s = await bot.db.update_settings(interaction.guild_id, **updates)
    lvl_ch = f"<#{s['levelup_channel_id']}>" if s.get("levelup_channel_id") else "Current chat channel"
    wk_ch = (
        f"<#{s['weekly_channel_id']}>"
        if s.get("weekly_channel_id")
        else (f"{lvl_ch} *(fallback)*" if s.get("levelup_channel_id") else "Not set yet")
    )

    await interaction.response.send_message(
        f"**Server Leveling Config**\n"
        f"• Level-up channel: {lvl_ch}\n"
        f"• Friday 8:30 PM EST highlights channel: {wk_ch}\n"
        f"• Voice XP: `{s['voice_xp_per_min']} XP/min` (requires `{s['voice_min_users']}` unmuted users)\n"
        f"• Role reward mode: `{s['reward_mode']}`\n"
        f"• Use `/xp_rules` and `/channels list` for message/reaction settings.",
        ephemeral=True,
    )


@bot.tree.command(name="import_arcane", description="Import your arcane_dump.json file")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(file="Attach arcane_dump.json")
async def import_arcane_cmd(
    interaction: discord.Interaction, file: discord.Attachment
) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        raw = await file.read()
        records = json.loads(raw.decode("utf-8"))
        if not isinstance(records, list):
            raise ValueError("JSON root must be a list of member objects.")
    except Exception as exc:
        await interaction.followup.send(f"Could not read JSON file: `{exc}`", ephemeral=True)
        return

    imported, clamped, skipped = await bot.db.import_arcane_records(
        interaction.guild_id, records
    )
    await interaction.followup.send(
        f"Imported **{imported}** members into the database.\n"
        f"• Rounded XP values safely clamped: **{clamped}**\n"
        f"• Skipped (missing ID): **{skipped}**",
        ephemeral=True,
    )


@bot.tree.command(name="export", description="Download a full JSON backup of your server's XP database")
@app_commands.default_permissions(manage_guild=True)
async def export_cmd(interaction: discord.Interaction) -> None:
    users = await bot.db.get_all_users(interaction.guild_id)
    payload = [
        {
            "userId": str(u["user_id"]),
            "username": u["username"],
            "level": u["level"],
            "xp": u["xp"],
            "text_xp": u.get("text_xp", 0),
            "messages": u["messages"],
            "voice_minutes": u["voice_minutes"],
            "reactions": u.get("reactions", 0),
        }
        for u in users
    ]
    buf = io.BytesIO(json.dumps(payload, indent=2).encode("utf-8"))
    await interaction.response.send_message(
        f"Exported **{len(payload)}** members.",
        file=discord.File(buf, filename=f"levels_backup_{interaction.guild_id}.json"),
        ephemeral=True,
    )


# ==================== VCSTATS CAPTURE COMMANDS ====================

vc_capture_group = app_commands.Group(
    name="vc_capture",
    description="Capture and import leaderboard pages from VCStats",
    default_permissions=discord.Permissions(administrator=True),
)


@vc_capture_group.command(name="start", description="Start listening for VCStats embeds in this channel")
async def vc_capture_start(interaction: discord.Interaction) -> None:
    bot.vc_captures[interaction.channel_id] = {"entries": {}, "unmatched": set()}
    await interaction.response.send_message(
        "Listening for **VCStats** embeds in this channel.\n"
        "1. Run VCStats's `/leaderboard` here and click through every page.\n"
        "2. Run `/vc_capture preview` to check the parsed hours.\n"
        "3. Run `/vc_capture commit` to save and add VC XP.",
        ephemeral=True,
    )


@vc_capture_group.command(name="preview", description="Preview captured VCStats members before saving")
@app_commands.describe(xp_per_min="XP per VC minute to preview (default 3 = 180 XP/hr)")
async def vc_capture_preview(
    interaction: discord.Interaction, xp_per_min: app_commands.Range[int, 0, 50] = 3
) -> None:
    session = bot.vc_captures.get(interaction.channel_id)
    if not session:
        await interaction.response.send_message("No active capture in this channel.", ephemeral=True)
        return

    entries = sorted(session["entries"].values(), key=lambda x: x["voice_minutes"], reverse=True)
    lines = [
        f"• <@{e['user_id']}> — **{e['voice_minutes'] / 60:,.1f}h** (+{e['voice_minutes'] * xp_per_min:,} XP)"
        for e in entries[:15]
    ]
    unmatched_note = ""
    if session["unmatched"]:
        sample = ", ".join(list(session["unmatched"])[:8])
        unmatched_note = f"\n\n**Unmatched usernames ({len(session['unmatched'])}):** {sample}"

    await interaction.response.send_message(
        f"**Captured {len(entries)} members** (top 15 shown at `{xp_per_min} XP/min`):\n"
        + ("\n".join(lines) if lines else "*None parsed yet — check PowerShell logs.*")
        + unmatched_note,
        ephemeral=True,
    )


@vc_capture_group.command(name="commit", description="Save captured VC hours into your database and add VC XP")
@app_commands.describe(xp_per_min="XP per VC minute (default 3 = 180 XP/hr; set 0 to store hours without XP)")
async def vc_capture_commit(
    interaction: discord.Interaction, xp_per_min: app_commands.Range[int, 0, 50] = 3
) -> None:
    session = bot.vc_captures.pop(interaction.channel_id, None)
    if not session or not session["entries"]:
        await interaction.response.send_message("Nothing captured to commit in this channel.", ephemeral=True)
        return

    entries = list(session["entries"].values())
    updated, xp_added = await bot.db.apply_vc_import(
        interaction.guild_id, entries, xp_per_min=xp_per_min
    )
    await bot.db.update_settings(interaction.guild_id, voice_xp_per_min=xp_per_min)

    await interaction.response.send_message(
        f"Imported VC time for **{updated}** members and added **{xp_added:,} total XP** "
        f"(`{xp_per_min} XP/min`). Live Voice XP rate is now set to `{xp_per_min} XP/min`.\n"
        f"Run `/leaderboard` to check the combined rankings (and `/reward sync` to update roles).",
        ephemeral=True,
    )


@vc_capture_group.command(name="cancel", description="Stop listening and discard captured data")
async def vc_capture_cancel(interaction: discord.Interaction) -> None:
    bot.vc_captures.pop(interaction.channel_id, None)
    await interaction.response.send_message("Cancelled VC capture session.", ephemeral=True)


bot.tree.add_command(vc_capture_group)

# ==================== XP EXPLOIT AUDIT (READ-ONLY) ====================

VOWELS = set("aeiou")
MASH_RUN_RE = re.compile(r"[bcdfghjklmnpqrstvwxyz]{5,}", re.IGNORECASE)
REPEAT_CHAR_RE = re.compile(r"(.)\1{4,}")


def analyze_message_for_exploit(
    content: str,
    words: list[str],
    has_img: bool,
    recent_contents: list[str],
    gap_from_prev_sec: Optional[float],
    msg_cooldown: int,
) -> tuple[int, list[str]]:
    """Returns (suspicion_score, list_of_reasons) for a single message."""
    score = 0
    reasons: list[str] = []
    norm = " ".join(content.lower().split())

    # 1. Keyboard smash / gibberish detection
    gibberish_words = 0
    for w in words:
        if len(w) >= 7:
            vowel_ratio = sum(1 for ch in w if ch in VOWELS) / len(w)
            if vowel_ratio < 0.15 or MASH_RUN_RE.search(w):
                gibberish_words += 1
        elif REPEAT_CHAR_RE.search(w):
            gibberish_words += 1

    if gibberish_words >= 2 or (len(words) >= 3 and gibberish_words / len(words) >= 0.4):
        score += 3
        reasons.append(f"Gibberish/smash ({gibberish_words} suspicious words)")

    # 2. Exact duplicate message spam
    if norm and len(norm) >= 6:
        dup_count = sum(1 for prev in recent_contents if prev == norm)
        if dup_count >= 1:
            score += 3 if dup_count >= 2 else 2
            reasons.append(f"Duplicate msg ({dup_count + 1}x)")

    # 3. Word-stuffing (trying to max out +4 XP/unique word cap)
    if len(words) >= 18:
        has_punct = any(p in content for p in (".", ",", "!", "?", ";", ":"))
        if not has_punct:
            score += 2
            reasons.append(f"Word-stuffing ({len(words)} unique words, no punctuation)")
        elif len(words) >= 25 and (len(content) / len(words)) < 4.5:
            score += 2
            reasons.append(f"Short-word stuffing ({len(words)} unique words)")

    # 4. Cooldown-pacing (sending right as msg_cooldown expires)
    if gap_from_prev_sec is not None and msg_cooldown > 0:
        if msg_cooldown <= gap_from_prev_sec <= msg_cooldown + 8:
            score += 1
            reasons.append(f"Cooldown-paced ({gap_from_prev_sec:.0f}s after last msg)")

    # 5. Low-effort image/link drop with no text
    if has_img and len(words) == 0 and gap_from_prev_sec is not None and gap_from_prev_sec <= 90:
        score += 1
        reasons.append("Rapid bare image drop")

    return score, reasons


@bot.tree.command(
    name="xp_audit",
    description="Read-only scan of the last 48h (non-bot messages) for potential XP exploits",
)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(
    hours="How many hours back to scan (default 48)",
    min_score="Sensitivity threshold: 2 = strict, 3 = balanced, 4 = high confidence",
)
async def xp_audit_cmd(
    interaction: discord.Interaction,
    hours: app_commands.Range[int, 1, 168] = 48,
    min_score: app_commands.Range[int, 2, 6] = 3,
) -> None:
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    settings = await bot.db.get_settings(guild.id)
    msg_cooldown = settings.get("msg_cooldown", 20)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    channels_to_scan: list[discord.TextChannel] = []
    for ch in guild.text_channels:
        if await bot.is_xp_channel(guild.id, ch):
            perms = ch.permissions_for(guild.me)
            if perms.view_channel and perms.read_message_history:
                channels_to_scan.append(ch)

    if not channels_to_scan:
        await interaction.followup.send(
            "No readable XP channels found. Make sure I have **Read Message History** permission.",
            ephemeral=True,
        )
        return

    user_recent_msgs: dict[int, list[str]] = {}
    user_last_ts: dict[int, datetime] = {}
    user_flagged_count: dict[int, int] = {}
    flagged_entries: list[dict[str, Any]] = []
    total_scanned = 0

    for ch in channels_to_scan:
        try:
            async for msg in ch.history(after=cutoff, oldest_first=True, limit=None):
                if msg.author.bot:
                    continue
                total_scanned += 1
                uid = msg.author.id
                words = extract_unique_words(msg.content)
                has_img = has_image_media(msg)

                prev_ts = user_last_ts.get(uid)
                gap = (msg.created_at - prev_ts).total_seconds() if prev_ts else None
                recent = user_recent_msgs.setdefault(uid, [])

                score, reasons = analyze_message_for_exploit(
                    content=msg.content,
                    words=words,
                    has_img=has_img,
                    recent_contents=recent,
                    gap_from_prev_sec=gap,
                    msg_cooldown=msg_cooldown,
                )

                user_last_ts[uid] = msg.created_at
                norm = " ".join(msg.content.lower().split())
                if norm:
                    recent.append(norm)
                    if len(recent) > 15:
                        recent.pop(0)

                if score >= min_score:
                    user_flagged_count[uid] = user_flagged_count.get(uid, 0) + 1
                    preview = msg.content.replace("\n", " ").strip()
                    if len(preview) > 120:
                        preview = preview[:117] + "..."
                    flagged_entries.append(
                        {
                            "user": msg.author.name,
                            "user_id": uid,
                            "channel": ch.name,
                            "timestamp": msg.created_at.strftime("%Y-%m-%d %H:%M UTC"),
                            "score": score,
                            "reasons": ", ".join(reasons),
                            "content": preview or "[image/attachment]",
                            "jump_url": msg.jump_url,
                        }
                    )
        except discord.Forbidden:
            continue

    flagged_entries.sort(key=lambda x: x["score"], reverse=True)

    # Build summary message
    top_users = sorted(user_flagged_count.items(), key=lambda x: x[1], reverse=True)[:10]
    if not flagged_entries:
        await interaction.followup.send(
            f"✅ Scanned **{total_scanned:,}** non-bot messages across **{len(channels_to_scan)}** "
            f"XP channel(s) from the last **{hours}h**.\n"
            f"No messages scored ≥ `{min_score}`.",
            ephemeral=True,
        )
        return

    user_lines = [f"• <@{uid}> (`{uid}`): **{cnt}** flagged" for uid, cnt in top_users]
    sample_lines = [
        f"• **[Score {e['score']}]** `{e['user']}` in `#{e['channel']}` — {e['reasons']}\n"
        f"  > `{e['content']}` ([jump]({e['jump_url']}))"
        for e in flagged_entries[:6]
    ]

    report_text = json.dumps(flagged_entries, indent=2)
    buf = io.BytesIO(report_text.encode("utf-8"))

    summary = (
        f"🔍 **XP Exploit Audit ({hours}h)**\n"
        f"• Messages scanned: **{total_scanned:,}** (across {len(channels_to_scan)} XP channels)\n"
        f"• Messages flagged (score ≥ `{min_score}`): **{len(flagged_entries)}**\n\n"
        f"**Most Flagged Members:**\n" + "\n".join(user_lines) + "\n\n"
        f"**Top Examples:**\n" + "\n".join(sample_lines) + "\n\n"
        f"Full report with jump links attached below."
    )

    await interaction.followup.send(
        content=summary[:1990],
        file=discord.File(buf, filename=f"xp_audit_{hours}h.json"),
        ephemeral=True,
    )

# ==================== 2026 WRAPPED RECAP ====================

from collections import Counter

STOP_WORDS = {
    "the", "and", "that", "have", "for", "not", "with", "you", "this", "but",
    "his", "from", "they", "say", "her", "she", "will", "one", "all", "would",
    "there", "their", "what", "out", "about", "who", "get", "which", "when",
    "make", "can", "like", "just", "him", "know", "take", "into", "your",
    "good", "some", "could", "them", "see", "other", "than", "then", "now",
    "its", "also", "been", "was", "are", "were", "has", "had", "did", "don",
    "got", "its", "im", "it", "is", "to", "in", "of", "on", "at", "be", "my",
    "me", "so", "up", "no", "if", "or", "an", "as", "by", "we", "he", "do",
    "lol", "yeah", "yes", "nah", "bro", "ok", "okay", "tho", "tbh", "fr",
}
CUSTOM_EMOJI_RE = re.compile(r"<a?:(\w+):\d+>")


def _fmt_hour(h: int) -> str:
    if h == 0:
        return "12 AM"
    if h < 12:
        return f"{h} AM"
    if h == 12:
        return "12 PM"
    return f"{h - 12} PM"


def _chronotype(h: Optional[int]) -> str:
    if h is None:
        return ""
    if 0 <= h < 5:
        return "Night Owl / Goblin"
    if 5 <= h < 12:
        return "Morning Chatter"
    if 12 <= h < 18:
        return "Afternoon Regular"
    return "Evening Crew"


def _longest_streak(day_set: set[str]) -> int:
    if not day_set:
        return 0
    days = sorted(datetime.strptime(d, "%Y-%m-%d").date() for d in day_set)
    best = cur = 1
    for i in range(1, len(days)):
        if (days[i] - days[i - 1]).days == 1:
            cur += 1
            best = max(best, cur)
        else:
            cur = 1
    return best

@bot.tree.command(
    name="wrapped_build",
    description="Scan 2026 non-bot messages to cache /wrapped stats (supports channel/days filters)",
)
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    channel="Optional single XP channel to scan (leave blank for all XP channels)",
    days="Optional lookback window in days (e.g. 30 for a quick test; blank scans from Jan 1, 2026)",
)
async def wrapped_build_cmd(
    interaction: discord.Interaction,
    channel: Optional[discord.TextChannel] = None,
    days: Optional[app_commands.Range[int, 1, 366]] = None,
) -> None:
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(days=days) if days else datetime(2026, 1, 1, tzinfo=timezone.utc)

    if channel is not None:
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.read_message_history):
            await interaction.followup.send(
                f"Missing View Channel / Read Message History in {channel.mention}.",
                ephemeral=True,
            )
            return
        channels = [channel]
    else:
        channels = [
            ch
            for ch in guild.text_channels
            if await bot.is_xp_channel(guild.id, ch)
            and ch.permissions_for(guild.me).view_channel
            and ch.permissions_for(guild.me).read_message_history
        ]

    if not channels:
        await interaction.followup.send("No readable XP channels found.", ephemeral=True)
        return

    print(f"[WRAPPED_BUILD] Starting scan of {len(channels)} channel(s) after {cutoff.isoformat()}")

    user_data: dict[int, dict[str, Any]] = {}
    total_msgs = 0
    scanned_channels = 0
    skipped_channels: list[str] = []

    for idx, ch in enumerate(channels, start=1):
        ch_msgs = 0
        try:
            async for msg in ch.history(after=cutoff, oldest_first=True, limit=None):
                if msg.author.bot:
                    continue
                ch_msgs += 1
                total_msgs += 1
                uid = msg.author.id
                d = user_data.setdefault(
                    uid,
                    {
                        "count": 0,
                        "channels": Counter(),
                        "words": Counter(),
                        "emojis": Counter(),
                        "replies": Counter(),
                        "hours": Counter(),
                        "days": Counter(),
                        "images": 0,
                        "smashes": 0,
                    },
                )
                d["count"] += 1
                d["channels"][ch.id] += 1

                dt_et = msg.created_at.astimezone(EASTERN_TZ)
                d["hours"][dt_et.hour] += 1
                d["days"][dt_et.strftime("%Y-%m-%d")] += 1

                if has_image_media(msg):
                    d["images"] += 1

                for em in CUSTOM_EMOJI_RE.findall(msg.content):
                    d["emojis"][f":{em}:"] += 1

                words = extract_unique_words(msg.content)
                for w in words:
                    if len(w) >= 3 and w not in STOP_WORDS:
                        d["words"][w] += 1

                if msg.reference and isinstance(msg.reference.resolved, discord.Message):
                    ref_author = msg.reference.resolved.author
                    if not ref_author.bot and ref_author.id != uid:
                        d["replies"][ref_author.id] += 1

                score, reasons = analyze_message_for_exploit(
                    content=msg.content,
                    words=words,
                    has_img=False,
                    recent_contents=[],
                    gap_from_prev_sec=None,
                    msg_cooldown=20,
                )
                if score >= 3 and any("Gibberish" in r for r in reasons):
                    d["smashes"] += 1

            scanned_channels += 1
            print(f"[WRAPPED_BUILD] ({idx}/{len(channels)}) #{ch.name}: {ch_msgs:,} messages")
        except discord.Forbidden:
            skipped_channels.append(f"#{ch.name} (Forbidden)")
            print(f"[WRAPPED_BUILD] ({idx}/{len(channels)}) SKIP #{ch.name}: Forbidden")
            continue
        except Exception as exc:
            skipped_channels.append(f"#{ch.name} ({type(exc).__name__})")
            print(f"[WRAPPED_BUILD] ({idx}/{len(channels)}) ERR #{ch.name}: {exc}")
            continue

    rows = []
    for uid, d in user_data.items():
        top_ch_id, top_ch_cnt = d["channels"].most_common(1)[0]
        top_word, top_word_cnt = d["words"].most_common(1)[0] if d["words"] else (None, 0)
        top_em, top_em_cnt = d["emojis"].most_common(1)[0] if d["emojis"] else (None, 0)
        top_rep_id, top_rep_cnt = d["replies"].most_common(1)[0] if d["replies"] else (None, 0)
        peak_hr = d["hours"].most_common(1)[0][0] if d["hours"] else None
        busy_day, busy_cnt = d["days"].most_common(1)[0] if d["days"] else (None, 0)

        rows.append(
            {
                "user_id": uid,
                "msg_count_2026": d["count"],
                "top_channel_id": top_ch_id,
                "top_channel_pct": round((top_ch_cnt / max(1, d["count"])) * 100),
                "top_word": top_word,
                "top_word_count": top_word_cnt,
                "top_emoji": top_em,
                "top_emoji_count": top_em_cnt,
                "top_reply_id": top_rep_id,
                "top_reply_count": top_rep_cnt,
                "peak_hour": peak_hr,
                "busiest_day": busy_day,
                "busiest_day_count": busy_cnt,
                "longest_streak": _longest_streak(set(d["days"].keys())),
                "images_sent": d["images"],
                "smashes_caught": d["smashes"],
            }
        )

    await bot.db.save_wrapped_2026(guild.id, rows)
    print(f"[WRAPPED_BUILD] Done: {total_msgs:,} msgs, {len(rows)} members cached.")

    skip_note = f"\nSkipped: {', '.join(skipped_channels)}" if skipped_channels else ""
    try:
        await interaction.followup.send(
            f"✅ Built **2026 Wrapped** from **{total_msgs:,}** messages across "
            f"**{scanned_channels}/{len(channels)}** channels for **{len(rows)}** members.{skip_note}",
            ephemeral=True,
        )
    except discord.HTTPException:
        # Interaction token may have expired on very long scans; DB cache is still saved.
        pass

@bot.tree.command(name="wrapped", description="View your Twon Server 2026 Wrapped card")
@app_commands.describe(member="Leave blank to view your own 2026 Wrapped")
async def wrapped_cmd(
    interaction: discord.Interaction, member: Optional[discord.Member] = None
) -> None:
    target = member or interaction.user
    data = await bot.db.get_user(interaction.guild_id, target.id)
    if not data:
        await interaction.response.send_message(
            f"{target.display_name} doesn't have any XP recorded yet.", ephemeral=True
        )
        return

    await interaction.response.defer()
    all_users = await bot.db.get_all_users(interaction.guild_id)
    rank_pos = await bot.db.get_rank(interaction.guild_id, target.id)
    wrapped = await bot.db.get_wrapped_2026(interaction.guild_id, target.id) or {}

    total_xp = max(0, int(data.get("xp", 0) or 0))
    text_xp = max(0, int(data.get("text_xp", 0) or 0))
    vc_mins = int(data.get("voice_minutes", 0) or 0)
    msgs_all = max(1, int(data.get("messages", 0) or 0))

    if total_xp > 0:
        txt_pct = max(0, min(100, round((text_xp / total_xp) * 100)))
        vc_pct = max(0, 100 - txt_pct) if vc_mins > 0 else 0
    else:
        txt_pct, vc_pct = 0, 0

    if vc_pct >= 80:
        archetype = "Voice Lurker"
    elif txt_pct >= 80:
        archetype = "Keyboard Warrior"
    else:
        archetype = "All-Rounder"

    top_ch = interaction.guild.get_channel(wrapped.get("top_channel_id") or 0)
    top_rep = interaction.guild.get_member(wrapped.get("top_reply_id") or 0)
    peak_hr = wrapped.get("peak_hour")

    cur_rank = get_current_rank(data["level"])
    rank_name = cur_rank[0] if cur_rank else None
    rank_color = cur_rank[1] if cur_rank else (47, 196, 178)

    stats = {
        "xp_per_msg": text_xp / msgs_all,
        "msg_count_2026": wrapped.get("msg_count_2026", data.get("messages", 0)),
        "images_sent": wrapped.get("images_sent", 0),
        "top_channel": f"#{top_ch.name}" if top_ch else "N/A",
        "top_channel_pct": wrapped.get("top_channel_pct", 0),
        "peak_hour_label": _fmt_hour(peak_hr) if peak_hr is not None else "N/A",
        "chronotype": _chronotype(peak_hr),
        "busiest_day": wrapped.get("busiest_day") or "N/A",
        "busiest_day_count": wrapped.get("busiest_day_count", 0),
        "longest_streak": wrapped.get("longest_streak", 0),
        "top_reply_name": f"@{top_rep.name}" if top_rep else "None yet",
        "top_reply_count": wrapped.get("top_reply_count", 0),
        "top_word": wrapped.get("top_word") or "N/A",
        "top_word_count": wrapped.get("top_word_count", 0),
        "top_emoji": wrapped.get("top_emoji") or "N/A",
        "top_emoji_count": wrapped.get("top_emoji_count", 0),
        "smashes_caught": wrapped.get("smashes_caught", 0),
    }

    png_bytes = await build_wrapped_card(
        avatar_url=target.display_avatar.replace(format="png", size=256).url,
        username=target.name,
        rank_pos=rank_pos,
        total_members=len(all_users),
        level=data["level"],
        total_xp=total_xp,
        txt_pct=txt_pct,
        vc_pct=vc_pct,
        voice_minutes=vc_mins,
        archetype=archetype,
        rank_name=rank_name,
        rank_color=rank_color,
        stats=stats,
    )
    await interaction.followup.send(
        file=discord.File(io.BytesIO(png_bytes), filename="wrapped_2026.png")
    )
if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Missing DISCORD_TOKEN in .env")
    bot.run(TOKEN)
